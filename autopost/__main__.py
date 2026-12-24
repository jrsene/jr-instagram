"""Piloto automático do Instagram.

Uso:
  python -m autopost run              # rotina completa: cataloga, monta o dia, publica o que venceu, gera prévia
  python -m autopost ingest           # baixa do Drive, cataloga e faz a curadoria das novas
  python -m autopost plan [--dias 7] [--data 2026-10-20]   # gera os posts dos próximos dias
  python -m autopost propor           # fluxo diário: planeja hoje (sem publicar) e lista as propostas para aprovação
  python -m autopost trocar <post> <nova> [<antiga>]       # troca a foto de um post pendente e refaz a montagem
  python -m autopost aprovar <post>   # aprova UM post e publica na hora (nada sai sem essa linha)
  python -m autopost publish          # publica só os posts aprovados e com horário vencido
  python -m autopost ciclo            # de hora em hora: prepara os próximos dias, manda para a fila do JR OS,
                                      # aplica o que o Junior decidiu lá e publica só o aprovado (respeita a pausa)
  python -m autopost preview          # gera output/preview.html
  python -m autopost onedrive-login   # conecta o OneDrive (uma vez só)
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

from . import captions, compose, curate, drive, jros, library, modelos_story, onedrive, site, voz

ROOT = Path(__file__).resolve().parent.parent
DIAS = ["seg", "ter", "qua", "qui", "sex", "sab", "dom"]


def load_cfg():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    # Decisão do dono (2026-10-24): fica em teste até a chave da Anthropic chegar, depois liga sozinho.
    if cfg.get("mode") == "dry_run" and cfg.get("ligar_com_chave") and os.environ.get("ANTHROPIC_API_KEY"):
        cfg["mode"] = cfg["ligar_com_chave"]
    return cfg


def _status(cfg):
    return {"dry_run": "rascunho", "approve": "pendente", "auto": "pronto"}[cfg.get("mode", "dry_run")]


def _save_post(db, cfg, when, ptype, rows, files, copy):
    copy = {**copy, "creditos": site.creditos(rows)}  # arquiteto e fotógrafo vão na legenda e marcados no post
    db.execute("insert into posts(created_at,scheduled_for,type,status,media_ids,files,caption,meta)"
               " values(?,?,?,?,?,?,?,?)",
               (datetime.now().isoformat(timespec="seconds"), when, ptype, _status(cfg),
                json.dumps([r["id"] for r in rows]), json.dumps([str(f) for f in files]),
                captions.full_caption(copy) if ptype != "story" else "", json.dumps(copy, ensure_ascii=False)))
    library.mark_used(db, [r["id"] for r in rows])


def _render_story(modelo: str, rows, cfg, base: Path, texto: str) -> Path:
    """Monta o story no modelo pedido; devolve o arquivo (jpg, ou mp4 no modelo player)."""
    cred = site.creditos(rows)
    if modelo == "player":
        return modelos_story.player(rows, cfg, base.with_suffix(".mp4"), text=texto, creditos=cred)
    fn = {"galeria": modelos_story.galeria, "editorial": modelos_story.editorial}.get(modelo)
    im = fn(rows, cfg, text=texto, creditos=cred) if fn else compose.story(rows, cfg, text=texto, creditos=cred)
    f = base.with_suffix(".jpg")
    im.save(f, quality=92)
    return f


def refazer_stories(db, cfg, log=print):
    """Stories já montados que ainda não saíram ganham os modelos novos do Canva (pedido de 11/11/2026)."""
    agora = datetime.now().isoformat(timespec="minutes")
    for p in db.execute("select * from posts where type='story' and status in ('pronto','aprovado','pendente','rascunho')"
                        " and scheduled_for>=? order by scheduled_for", (agora,)).fetchall():
        meta = json.loads(p["meta"] or "{}")
        texto = meta.get("texto_story") or ""
        if meta.get("modelo") or texto.startswith("Há "):
            continue
        ids = json.loads(p["media_ids"] or "[]")
        rows = [r for r in db.execute(f"select * from media where id in ({','.join('?' * len(ids))})", ids)] if ids else []
        if not rows:
            continue
        # título antigo da IA ("…: reforma completa entregue") dá lugar ao nome do projeto
        texto = ((site.creditos(rows).get("albuns") or [{}])[0].get("album") or texto)
        modelo = modelos_story.escolher(p["id"])
        if modelo == "player" and len(rows) < 2:
            modelo = ["galeria", "editorial"][p["id"] % 2]
        try:
            antigo = Path(json.loads(p["files"])[0])
            f = _render_story(modelo, rows, cfg, antigo.with_name(antigo.stem + "_v2"), texto)
        except Exception as e:
            log(f"  story #{p['id']}: não deu para refazer ({type(e).__name__}: {str(e)[:120]})")
            continue
        db.execute("update posts set files=?, meta=? where id=?",
                   (json.dumps([str(f)]), json.dumps({**meta, "modelo": modelo}, ensure_ascii=False), p["id"]))
        log(f"  story #{p['id']} refeito no modelo {modelo}")
    db.commit()


def plan_day(db, cfg, day: date, log=print):
    # fora do modo teste, rascunho antigo não conta: o dia é montado de novo para publicar de verdade
    teste = "" if cfg.get("mode") == "dry_run" else " and status!='rascunho'"
    if db.execute("select 1 from posts where substr(scheduled_for,1,10)=?" + teste, (day.isoformat(),)).fetchone():
        log(f"{day}: já planejado")
        return
    ag = cfg.get("agenda", {}).get(DIAS[day.weekday()], {}) or {}
    hr = cfg.get("horarios", {})
    out = ROOT / "output" / day.isoformat()
    out.mkdir(parents=True, exist_ok=True)
    seed = day.toordinal()
    used: set = set()
    log(f"{day} ({DIAS[day.weekday()]}):")

    kind = ag.get("feed")
    if kind:
        try:
            when = f"{day}T{hr.get('feed', '18:30')}"
            rows, files, copy, tipo = [], [], None, ("reel" if kind == "reel" else "feed")
            if kind == "foto":
                rows = library.pick(db, cfg, 1)
                if rows:
                    files = [out / "feed.jpg"]
                    compose.single(rows[0], cfg).save(files[0], quality=93)
            elif kind == "montagem":
                n = [3, 4, 2][seed % 3]
                rows = library.pick(db, cfg, n, group_by_day=True)
                if len(rows) >= 2:
                    files = [out / "feed_montagem.jpg"]
                    compose.collage(rows, cfg, seed=seed).save(files[0], quality=93)
            elif kind == "carrossel":
                rows = library.pick(db, cfg, 6, group_by_day=True)
                if len(rows) >= 2:
                    for i, im in enumerate(compose.carousel(rows, cfg, seed=seed)):
                        f = out / f"carrossel_{i + 1:02d}.jpg"
                        im.save(f, quality=93)
                        files.append(f)
            elif kind == "reel":
                vids = library.pick(db, cfg, 1, kind="video", nota="nota_stories")
                if vids:
                    rows = vids
                    copy = captions.write(rows, cfg, "reel", log=log)  # legenda e título do reel saem antes do vídeo
                    reel = compose.video_reel(vids[0], out / "reel.mp4", cfg=cfg, log=log,
                                              texto=copy.get("texto_story"), creditos=site.creditos(vids))
                    if reel:
                        files = [reel]
                    else:  # vídeo curto não vira reel: sai como post de foto
                        files = [out / "feed.jpg"]
                        compose.single(vids[0], cfg).save(files[0], quality=93)
                        tipo = "feed"
                        log("  vídeo curto: sai como post de foto, não como reel")
                else:
                    # 15 fotos a 2,4 s cada, com transições de 0,4 s, dão cerca de 30 s: abaixo disso não é reel
                    rows = library.pick(db, cfg, 15, group_by_day=True)
                    if len(rows) < 15:
                        rows = library.pick(db, cfg, 1)
                        if rows:
                            files = [out / "feed.jpg"]
                            compose.single(rows[0], cfg).save(files[0], quality=93)
                            tipo = "feed"
                            log("  fotos insuficientes para 30 s: sai como post de foto, não como reel")
                    if len(rows) >= 15:
                        music = sorted((ROOT / cfg.get("visual", {}).get("musica_pasta", "assets/music")).glob("*.mp3"))
                        mus = music[seed % len(music)] if music else None
                        copy = captions.write(rows, cfg, kind, log=log)
                        vo = voz.falar(copy.get("narracao", ""), cfg, out / "narracao.wav", log=log)
                        files = [compose.reel(rows, cfg, out / "reel.mp4", music=mus, voice=vo,
                                              falado=copy.get("narracao", "") if vo else "")]
                        if vo:
                            log(f"  narração: “{copy['narracao']}”")
            if files:
                copy = copy or captions.write(rows, cfg, kind, log=log)
                _save_post(db, cfg, when, tipo, rows, files, copy)
                used |= {r["id"] for r in rows}
                log(f"  feed/{kind}: {len(rows)} mídia(s) → {copy['legenda'][:60]}")
            else:
                log(f"  feed/{kind}: mídia insuficiente, pulando")
        except Exception as e:  # um post com problema não derruba o resto do dia
            log(f"  ! feed/{kind} falhou: {type(e).__name__}: {e}")

    ex = cfg.get("extras", {}) or {}
    if ex.get("resumo_semana") == DIAS[day.weekday()] and not kind:
        rows = week_media(db, day, nota=cfg.get("regras", {}).get("nota_feed", 0.75))
        if len(rows) >= 4:
            music = sorted((ROOT / cfg.get("visual", {}).get("musica_pasta", "assets/music")).glob("*.mp3"))
            copy = captions.write(rows, cfg, "resumo da semana (reel com os melhores momentos dos últimos 7 dias)", log=log)
            vo = voz.falar(copy.get("narracao", ""), cfg, out / "narracao_resumo.wav", log=log)
            files = [compose.reel(rows, cfg, out / "resumo_semana.mp4",
                                  music=music[seed % len(music)] if music else None, voice=vo,
                                  falado=copy.get("narracao", "") if vo else "")]
            _save_post(db, cfg, f"{day}T{hr.get('feed', '18:30')}", "reel", rows, files, copy)
            log(f"  resumo da semana: {len(rows)} fotos")

    times = hr.get("stories", ["09:00", "13:00", "20:00"])
    if ex.get("lembranca") == DIAS[day.weekday()]:
        rows = memories(db, day, exclude=used)
        if rows:
            anos = day.year - int(rows[0]["taken_at"][:4])
            f = out / "story_lembranca.jpg"
            compose.story(rows, cfg, text=f"Há {anos} ano{'s' if anos > 1 else ''}…", selo="Lembrança").save(f, quality=92)
            _save_post(db, cfg, f"{day}T{times[-1]}", "story", rows, [f], {"texto_story": f"Há {anos} anos", "legenda": "", "hashtags": [], "alt_text": ""})
            used |= {r["id"] for r in rows}
            log(f"  lembrança: foto de {rows[0]['taken_at'][:10]}")

    for i in range(ag.get("stories", 0) or 0):
        modelo = modelos_story.escolher(seed + i)  # os modelos do Canva se revezam
        rows = []
        if modelo == "player":  # vídeo com as fotos da mesma obra passando em slide
            for n in (5, 4, 3, 2):
                rows = library.pick(db, cfg, n, group_by_day=True, exclude=used, nota="nota_stories")
                if len(rows) >= n:
                    break
            if len(rows) < 2:
                modelo, rows = "galeria", []
        rows = rows or library.pick(db, cfg, 1, exclude=used, nota="nota_stories")
        if not rows:
            log("  story: sem mídia nova, pulando")
            break
        copy = captions.write(rows, cfg, "story", log=log)
        f = _render_story(modelo, rows, cfg, out / f"story_{i + 1}", copy["texto_story"])
        _save_post(db, cfg, f"{day}T{times[i % len(times)]}", "story", rows, [f], {**copy, "modelo": modelo})
        used |= {r["id"] for r in rows}
        log(f"  story {i + 1} ({modelo}): “{copy['texto_story']}”")
    db.commit()


def memories(db, day: date, exclude=(), janela=3) -> list:
    """Fotos tiradas nesta mesma época (±janela dias) em anos anteriores: a melhor delas."""
    md = {(day + timedelta(days=d)).strftime("%m-%d") for d in range(-janela, janela + 1)}
    rows = [r for r in db.execute("select * from media where kind='image' and ok=1 and taken_at<? "
                                  "order by score desc", (f"{day.year}-01-01",))
            if r["taken_at"][5:10] in md and r["id"] not in exclude]
    return rows[:1]


def week_media(db, day: date, n=8, nota=0.75) -> list:
    """As melhores fotos usadas nos posts dos últimos 7 dias, para o resumo da semana."""
    ids: list = []
    for (m,) in db.execute("select media_ids from posts where scheduled_for>=? and scheduled_for<? and type!='reel'"
                           " and status in ('publicado','pronto','aprovado')",
                           ((day - timedelta(days=7)).isoformat(), day.isoformat())):
        ids += [i for i in json.loads(m) if i not in ids]
    if not ids:
        return []
    rows = db.execute(f"select * from media where kind='image' and ok=1 and score>=? and id in ({','.join('?' * len(ids))})",
                      [nota] + ids).fetchall()
    return sorted(rows, key=lambda r: r["taken_at"] or "")[:n] if len(rows) <= n else \
        sorted(sorted(rows, key=lambda r: -r["score"])[:n], key=lambda r: r["taken_at"] or "")


def publish_due(db, cfg, log=print):
    if cfg.get("mode") == "dry_run":
        log("modo dry_run: nada é publicado")
        if os.environ.get("IG_ACCESS_TOKEN"):  # só confere se o token responde e é a conta certa
            try:
                from .publisher import Publisher
                c = Publisher(cfg, ROOT).conta()
                ok = str(c.get("user_id")) == os.environ.get("IG_USER_ID")
                log(f"instagram: @{c.get('username')} ({c.get('account_type')}, {c.get('media_count')} posts)"
                    f" · id {'confere' if ok else 'NÃO confere com IG_USER_ID'}")
            except Exception as e:
                log(f"instagram: token com problema: {str(e)[:300]}")
        return
    from .publisher import Publisher
    pub = Publisher(cfg, ROOT)
    now = datetime.now().isoformat(timespec="minutes")
    # post que perdeu o horário por mais de 3h não sai atrasado (ex.: piloto ficou parado)
    limite = (datetime.now() - timedelta(hours=3)).isoformat(timespec="minutes")
    n = db.execute("update posts set status='atrasado' where status in ('pronto','aprovado') and scheduled_for<?",
                   (limite,)).rowcount
    if n:
        log(f"  {n} post(s) passaram do horário e não serão publicados")
    # rede de segurança: post montado antes do filtro novo (ou com foto que caiu na curadoria) não sai
    regras = cfg.get("regras", {})
    for p in db.execute("select id, type, media_ids from posts where status in ('pronto','aprovado')").fetchall():
        nota = regras.get("nota_stories", 0.6) if p["type"] == "story" else regras.get("nota_feed", 0.75)
        ids = json.loads(p["media_ids"] or "[]")
        boas = db.execute(f"select count(*) from media where (ok=1 and score>=? or kind='video') and id in ({','.join('?' * len(ids))})",
                          [nota] + ids).fetchone()[0] if ids else 0
        if boas < len(ids):
            db.execute("update posts set status='descartado', error='foto abaixo da régua de qualidade' where id=?", (p["id"],))
            log(f"  post #{p['id']} ({p['type']}) descartado: tem foto abaixo da régua")
    db.commit()
    for p in db.execute("select * from posts where status in ('pronto','aprovado') and scheduled_for<=? "
                        "order by scheduled_for", (now,)).fetchall():
        try:
            meta = json.loads(p["meta"] or "{}")
            igid = pub.publish(p["type"], [Path(f) for f in json.loads(p["files"])], p["caption"], meta.get("alt_text", ""),
                               marcar=(meta.get("creditos") or {}).get("marcar", []))
            db.execute("update posts set status='publicado', ig_id=? where id=?", (igid, p["id"]))
            log(f"  ✓ publicado #{p['id']} ({p['type']}) → {igid}")
        except Exception as e:
            db.execute("update posts set status='erro', error=? where id=?", (str(e)[:500], p["id"]))
            log(f"  ✗ #{p['id']}: {e}")
        db.commit()


def _descreve(m) -> str:
    """Linha de identificação de uma foto, sem caminho de arquivo (o log do Actions é público)."""
    obra = site.creditos([m])
    if str(m["path"] or "").startswith("site:") and obra.get("link"):
        return f"galeria do site · {obra['link']}"
    return f"foto própria · tirada em {(m['taken_at'] or '')[:10] or 'data desconhecida'}"


def propostas(db, cfg, hoje: date) -> str:
    """Texto do dia: o que o sistema pretende publicar, com foto, destino e legenda. Não publica nada."""
    rows = db.execute("select * from posts where status='pendente' and substr(scheduled_for,1,10)>=?"
                      " order by scheduled_for, id", (hoje.isoformat(),)).fetchall()
    if not rows:
        return "Nenhuma proposta aguardando aprovação."
    out = [f"{len(rows)} proposta(s) aguardando aprovação (nada foi publicado):", ""]
    for p in rows:
        ids = json.loads(p["media_ids"] or "[]")
        midias = [db.execute("select * from media where id=?", (i,)).fetchone() for i in ids]
        meta = json.loads(p["meta"] or "{}")
        destino = "story" if p["type"] == "story" else p["type"]
        out.append(f"#{p['id']} · {destino} · {p['scheduled_for'].replace('T', ' ')}")
        for m in midias:
            if m is not None:
                out.append(f"   foto {m['id']}: {_descreve(m)}")
        if p["type"] == "story":
            out.append(f"   texto do story: {meta.get('texto_story', '')}")
        else:
            out.append("   legenda: " + (p["caption"] or "").replace("\n", " / "))
        out.append(f"   trocar foto: trocar {p['id']} <id nova> [<id antiga>]")
        out.append(f"   aprovar e publicar: aprovar {p['id']}")
        out.append("")
    return "\n".join(out).rstrip()


def _refaz_midia(p, rows, cfg, meta, out: Path):
    """Refaz os arquivos do post com as fotos novas, no mesmo formato que o plano usou."""
    seed = date.fromisoformat(p["scheduled_for"][:10]).toordinal()
    antigos = json.loads(p["files"] or "[]")
    if p["type"] == "story":
        texto = meta.get("texto_story") or ""
        albuns = site.creditos(rows).get("albuns") or []
        if albuns and not texto.startswith("Há "):
            texto = albuns[0]["album"]  # mesmo critério do refazer_stories
        base = out / f"troca_{p['id']}_{rows[0]['id']}"
        return [_render_story(meta.get("modelo", "galeria"), rows, cfg, base, texto)], texto
    if len(antigos) > 1:  # carrossel
        files = []
        for i, im in enumerate(compose.carousel(rows, cfg, seed=seed)):
            f = out / f"carrossel_{i + 1:02d}_troca_{p['id']}.jpg"
            im.save(f, quality=93)
            files.append(f)
        return files, None
    if len(rows) == 1:  # foto
        f = out / f"feed_troca_{p['id']}.jpg"
        compose.single(rows[0], cfg).save(f, quality=93)
        return [f], None
    f = out / f"feed_montagem_troca_{p['id']}.jpg"  # montagem
    compose.collage(rows, cfg, seed=seed).save(f, quality=93)
    return [f], None


def trocar(db, cfg, post_id: int, nova: int, antiga: int | None = None, log=print):
    """Troca uma foto de um post que ainda aguarda aprovação. O post volta a 'pendente' para nova aprovação."""
    p = db.execute("select * from posts where id=?", (post_id,)).fetchone()
    if p is None or p["status"] != "pendente":
        log(f"#{post_id}: só dá para trocar foto de post que aguarda aprovação")
        return
    if p["type"] == "reel":
        log(f"#{post_id}: reel não troca foto por aqui; peça para refazer o reel")
        return
    ids = json.loads(p["media_ids"] or "[]")
    if antiga is None:
        if len(ids) != 1:
            log(f"#{post_id}: tem {len(ids)} fotos; diga qual trocar: trocar {post_id} <nova> <antiga>")
            return
        antiga = ids[0]
    if antiga not in ids:
        log(f"#{post_id}: a foto {antiga} não está nesse post")
        return
    if nova in ids:
        log(f"#{post_id}: a foto {nova} já está nesse post")
        return
    nova_row = db.execute("select * from media where id=? and kind='image' and ok=1", (nova,)).fetchone()
    if nova_row is None:
        log(f"foto {nova} não existe no catálogo ou não passou na curadoria")
        return
    ids = [nova if i == antiga else i for i in ids]
    rows = [db.execute("select * from media where id=?", (i,)).fetchone() for i in ids]
    meta = json.loads(p["meta"] or "{}")
    out = ROOT / "output" / p["scheduled_for"][:10]
    out.mkdir(parents=True, exist_ok=True)
    try:
        files, texto = _refaz_midia(p, rows, cfg, meta, out)
    except Exception as e:
        log(f"#{post_id}: não consegui refazer a montagem ({type(e).__name__}: {str(e)[:150]})")
        return
    meta["creditos"] = site.creditos(rows)
    if texto is not None:
        meta["texto_story"] = texto
    caption = "" if p["type"] == "story" else captions.full_caption(meta)
    db.execute("update posts set media_ids=?, files=?, caption=?, meta=?, status='pendente', error=null where id=?",
               (json.dumps(ids), json.dumps([str(f) for f in files]), caption, json.dumps(meta, ensure_ascii=False), post_id))
    db.commit()
    log(f"#{post_id}: foto {antiga} trocada pela {nova}; montagem refeita, aguardando sua aprovação")


def aprovar(db, cfg, post_id: int, log=print):
    """Única porta para publicar: aprova o post e publica na hora."""
    p = db.execute("select * from posts where id=?", (post_id,)).fetchone()
    if p is None or p["status"] != "pendente":
        log(f"#{post_id}: não está aguardando aprovação")
        return
    agora = datetime.now().isoformat(timespec="minutes")
    db.execute("update posts set status='aprovado', scheduled_for=? where id=?", (agora, post_id))
    db.commit()
    log(f"#{post_id}: aprovado pelo Junior; publicando agora")
    publish_due(db, cfg, log=log)


def _pedido_troca(valor):
    """trocarFoto do JR OS: {"indice": 0, "pedidoEm": "..."} (ou só o número, por compatibilidade)."""
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, int):
        return valor, f"indice-{valor}"
    if isinstance(valor, dict) and isinstance(valor.get("indice"), int) and not isinstance(valor.get("indice"), bool):
        return valor["indice"], str(valor.get("pedidoEm") or f"indice-{valor['indice']}")
    return None


def _horario_valido(txt) -> bool:
    try:
        return isinstance(txt, str) and len(txt) == 16 and bool(datetime.strptime(txt, "%Y-%m-%dT%H:%M"))
    except ValueError:
        return False


def _viu_o_conteudo_atual(it, meta, arquivos_atuais) -> bool:
    """A aprovação só vale se o JR OS mostrava exatamente os arquivos que vão sair."""
    lista = it.get("arquivos")
    if not isinstance(lista, list) or not meta.get("jros_caminhos"):
        return False
    caminhos = [a.get("caminho") if isinstance(a, dict) else a for a in lista]
    return caminhos == meta["jros_caminhos"] and meta.get("jros_arquivos") == arquivos_atuais


def aplicar_decisoes(db, cfg, itens, log=print):
    """Leva para o piloto o que o Junior decidiu na fila do JR OS: horário, legenda, texto do story,
    pedido de outra foto, cancelar, voltar para aprovação ou aprovar. Só mexe em post que ainda não saiu."""
    for it in itens or []:
        if not isinstance(it, dict):
            continue
        pid = jros.post_id(it.get("idExterno"))
        p = db.execute("select * from posts where id=?", (pid,)).fetchone() if pid is not None else None
        if p is None or p["status"] not in ("pendente", "aprovado"):
            continue
        meta = json.loads(p["meta"] or "{}")
        mudou_conteudo = False
        quando = it.get("agendadoPara")
        if _horario_valido(quando) and quando != (p["scheduled_for"] or "")[:16]:
            db.execute("update posts set scheduled_for=? where id=?", (quando, pid))
            log(f"  #{pid}: horário mudado no JR OS para {quando.replace('T', ' ')}")
        legenda = it.get("legenda")
        if p["type"] != "story" and isinstance(legenda, str) and legenda.strip() and legenda != (p["caption"] or ""):
            db.execute("update posts set caption=? where id=?", (legenda, pid))
            log(f"  #{pid}: legenda editada no JR OS")
        texto = it.get("textoStory")
        if p["type"] == "story" and isinstance(texto, str) and texto.strip() and texto != meta.get("texto_story", ""):
            ids = json.loads(p["media_ids"] or "[]")
            rows = [db.execute("select * from media where id=?", (i,)).fetchone() for i in ids]
            rows = [r for r in rows if r is not None]
            try:
                antigo = Path(json.loads(p["files"])[0])
                f = _render_story(meta.get("modelo") or "galeria", rows, cfg, antigo.with_name(f"{antigo.stem}_texto_{pid}"), texto)
                meta["texto_story"] = texto
                db.execute("update posts set files=?, meta=? where id=?",
                           (json.dumps([str(f)]), json.dumps(meta, ensure_ascii=False), pid))
                mudou_conteudo = True
                log(f"  #{pid}: texto do story trocado no JR OS; story refeito")
            except Exception as e:
                log(f"  #{pid}: não consegui refazer o story com o texto novo ({type(e).__name__}: {str(e)[:120]})")
        troca = _pedido_troca(it.get("trocarFoto"))
        atendidas = meta.get("jros_trocas_atendidas", [])
        if troca and troca[1] not in atendidas:
            indice, marca = troca
            ids = json.loads(p["media_ids"] or "[]")
            if p["type"] == "reel":
                log(f"  #{pid}: reel não troca foto; cancele no JR OS se não quiser esse reel")
            elif not 0 <= indice < len(ids):
                log(f"  #{pid}: pedido de troca da foto {indice + 1}, mas o post tem {len(ids)}")
            else:
                nota = "nota_stories" if p["type"] == "story" else "nota_feed"
                nova = library.pick(db, cfg, 1, exclude=ids, nota=nota)
                if not nova:
                    log(f"  #{pid}: não há outra foto boa para trocar")
                else:
                    db.execute("update posts set status='pendente' where id=?", (pid,))
                    db.commit()
                    trocar(db, cfg, pid, nova[0]["id"], ids[indice], log=log)
                    library.mark_used(db, [nova[0]["id"]])
                    mudou_conteudo = True
            meta = json.loads(db.execute("select meta from posts where id=?", (pid,)).fetchone()["meta"] or "{}")
            meta["jros_trocas_atendidas"] = (atendidas + [marca])[-20:]
            db.execute("update posts set meta=? where id=?", (json.dumps(meta, ensure_ascii=False), pid))
        status = it.get("status")
        agora_p = db.execute("select meta, files from posts where id=?", (pid,)).fetchone()
        atual = json.loads(agora_p["meta"] or "{}")
        arquivos_atuais = json.loads(agora_p["files"] or "[]")
        if mudou_conteudo:
            novo = "pendente"  # conteúdo novo volta para a aprovação dele
        elif status == "aprovado" and not _viu_o_conteudo_atual(it, atual, arquivos_atuais):
            # aprovação dada a uma versão antiga (ex.: antes de trocar a foto) não vale para a nova
            novo = "pendente"
        else:
            novo = {"aprovado": "aprovado", "aguardando_aprovacao": "pendente", "cancelado": "cancelado"}.get(status)
        if novo and novo != db.execute("select status from posts where id=?", (pid,)).fetchone()["status"]:
            db.execute("update posts set status=? where id=?", (novo, pid))
            log(f"  #{pid}: {dict(aprovado='aprovado', pendente='aguardando aprovação', cancelado='cancelado')[novo]} no JR OS")
        db.commit()


def segura_prontos(db, log=print):
    """Post montado no modo automático antigo (status 'pronto') não sai sozinho: volta para aprovação."""
    n = db.execute("update posts set status='pendente' where status='pronto'").rowcount
    db.commit()
    if n:
        log(f"{n} post(s) do modo automático antigo voltaram para aprovação")
    return n


def ciclo(db, cfg, cli, agora=None, log=print):
    """Rodada de hora em hora com a fila do JR OS. Qualquer falha na conversa com o JR OS: nada é publicado."""
    agora = agora or datetime.now()
    segura_prontos(db, log)
    estado = cli.estado()
    aplicar_decisoes(db, cfg, estado.get("itens"), log=log)
    desde = jros.desde_padrao(agora.date())
    jros.enviar_arquivos_pendentes(db, cli, desde, log=log)
    cli.sincronizar(jros.itens_para_sincronizar(db, _descreve, desde))
    liberado, motivo = jros.publicacao_liberada(estado.get("controle"), agora)
    if not liberado:
        log(f"fila do JR OS: nada publicado ({motivo})")
        return False
    publish_due(db, cfg, log=log)
    try:  # devolve ao JR OS o que saiu, falhou ou perdeu o horário
        cli.sincronizar(jros.itens_para_sincronizar(db, _descreve, desde))
    except jros.FilaIndisponivel as e:
        log(f"fila do JR OS: resultado não enviado ({e}); vai na próxima rodada")
    return True


def preview(db):
    rows = db.execute("select * from posts order by scheduled_for").fetchall()
    out = ROOT / "output"
    cards = []
    for p in rows:
        files = [Path(f) for f in json.loads(p["files"])]
        media = "".join(
            f'<video src="{f.relative_to(out).as_posix()}" controls muted loop playsinline></video>' if f.suffix == ".mp4"
            else f'<img src="{f.relative_to(out).as_posix()}" loading="lazy">' for f in files)
        meta = json.loads(p["meta"] or "{}")
        text = p["caption"] or meta.get("texto_story", "")
        cards.append(f'<article class="{p["type"]}"><div class="m">{media}</div><div class="t">'
                     f'<b>#{p["id"]} · {p["type"]} · {p["scheduled_for"].replace("T", " ")}</b>'
                     f'<span class="s">{p["status"]}</span><p>{text}</p></div></article>')
    html = f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Prévia do Instagram</title><style>
body{{font:15px/1.45 system-ui,sans-serif;margin:0;background:#f4efe8;color:#222}}
h1{{padding:20px 16px 0;margin:0}} main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:18px;padding:16px}}
article{{background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px #0001}}
.m{{display:flex;overflow-x:auto;scroll-snap-type:x mandatory}} .m>*{{width:100%;flex:0 0 100%;scroll-snap-align:start;display:block}}
.t{{padding:10px 14px}} .s{{float:right;font-size:12px;background:#eee;padding:2px 8px;border-radius:9px}}
p{{white-space:pre-wrap;margin:6px 0 0}}</style>
<h1>Prévia · {len(rows)} posts</h1><main>{''.join(cards)}</main>"""
    (out / "preview.html").write_text(html)
    return out / "preview.html"


def refazer_perfil(db, cfg):
    """Quando perfil.versao sobe, refaz a curadoria (com IA) e os posts ainda não publicados."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return
    marca = ROOT / "data" / f".perfil_v{cfg.get('perfil', {}).get('versao', 1)}"
    if marca.exists():
        return
    n = db.execute("update media set ok=null where ok is not null and kind='image' and path not like 'site:%'").rowcount
    p = db.execute("delete from posts where status in ('rascunho','pendente','pronto','aprovado') "
                   "and substr(scheduled_for,1,10)>=?", (date.today().isoformat(),)).rowcount
    db.commit()
    marca.parent.mkdir(exist_ok=True)
    marca.touch()
    print(f"perfil mudou: {n} foto(s) voltam para a curadoria e {p} post(s) futuro(s) serão refeitos")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="autopost")
    ap.add_argument("cmd", choices=["run", "ingest", "plan", "propor", "ciclo", "trocar", "aprovar", "publish", "preview", "onedrive-login"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--dias", type=int, default=1)
    ap.add_argument("--data")
    a = ap.parse_args(argv)
    if a.cmd == "onedrive-login":
        return onedrive.login()
    cfg = load_cfg()
    db = library.connect(ROOT)
    if cfg.get("mode") != "auto":
        segura_prontos(db)  # nada montado no modo automático antigo sai sem aprovação
    if a.cmd == "ciclo":
        a.dias = max(a.dias, int((cfg.get("jros") or {}).get("dias_adiante", 3)))
    # a rodada é de hora em hora; buscar e avaliar fotos novas (que custa IA) só a cada `ingestao_horas`
    marca = ROOT / "data" / ".ultima_ingestao"
    ingerir = a.cmd == "ingest" or not marca.exists() or \
        (datetime.now().timestamp() - marca.stat().st_mtime) / 3600 >= cfg.get("ingestao_horas", 6)
    if a.cmd == "run" and not ingerir:
        print("fotos novas: já buscadas há pouco, só publicando o que venceu")
    if a.cmd in ("run", "ingest", "propor", "ciclo") and ingerir:
        marca.parent.mkdir(exist_ok=True)
        marca.touch()
        refazer_perfil(db, cfg)
        for nome, fn in (("lendo a galeria do site", lambda: f"{site.sync(db, cfg)} nova(s)"),
                         ("lendo o OneDrive", lambda: f"{onedrive.sync(db, cfg)} nova(s)"),
                         ("baixando do Drive", lambda: f"{drive.sync(ROOT, cfg)} arquivo(s)")):
            try:
                print(f"{nome}… {fn()}")
            except Exception as e:  # uma fonte fora do ar não impede o resto
                print(f"{nome}… falhou: {type(e).__name__}: {str(e)[:200]}")
        print(f"catalogando… {library.ingest(ROOT, cfg)} nova(s)")
        try:  # falha na curadoria não pode impedir a publicação do dia
            print(f"curadoria… {curate.curate(db, cfg)} avaliada(s)")
        except Exception as e:
            print(f"curadoria… falhou: {type(e).__name__}: {str(e)[:200]}")
        r = cfg.get("regras", {})
        q = lambda m: db.execute("select count(*) from media where kind='image' and ok=1 and score>=?", (m,)).fetchone()[0]
        print(f"fotos boas: {q(r.get('nota_feed', 0.75))} para o feed, {q(r.get('nota_stories', 0.6))} para stories")
    if a.cmd in ("run", "plan", "propor", "ciclo") and cfg.get("mode") != "dry_run":
        # rascunhos do modo teste que ainda não venceram são refeitos (agora com legenda da IA e status certo)
        n = db.execute("delete from posts where status='rascunho' and scheduled_for>?",
                       (datetime.now().isoformat(timespec="minutes"),)).rowcount
        db.commit()
        if n:
            print(f"{n} rascunho(s) do modo teste refeito(s) para publicar")
    if a.cmd in ("run", "plan", "propor", "ciclo"):
        start = date.fromisoformat(a.data) if a.data else date.today()
        for i in range(a.dias):
            plan_day(db, cfg, start + timedelta(days=i))
    if a.cmd == "trocar":
        trocar(db, cfg, int(a.args[0]), int(a.args[1]), int(a.args[2]) if len(a.args) > 2 else None)
    if a.cmd == "aprovar":
        aprovar(db, cfg, int(a.args[0]))
    if a.cmd in ("run", "plan", "propor", "ciclo"):
        refazer_stories(db, cfg)
    if a.cmd == "ciclo":
        try:
            ciclo(db, cfg, jros.Cliente.do_ambiente(cfg))
        except jros.FilaIndisponivel as e:
            print(f"fila do JR OS: nada publicado ({e})")
    if a.cmd in ("run", "publish"):
        publish_due(db, cfg)
    if a.cmd in ("propor", "trocar", "aprovar"):
        print(propostas(db, cfg, date.today()))
    if a.cmd in ("run", "plan", "propor", "ciclo", "trocar", "aprovar", "preview"):
        print("prévia:", preview(db))


if __name__ == "__main__":
    sys.exit(main())
