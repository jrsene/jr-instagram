"""Fila do Instagram no JR OS (pedido do Junior em 24/12/2026).

O piloto deixa cada post pronto com antecedência e manda para a fila do JR OS, onde o Junior vê a prévia,
edita legenda e horário, pede outra foto, cancela ou aprova. Na hora, o piloto só publica o que está
aprovado lá, e nada sai com o controle do JR OS pausado ou fora dos dias permitidos.

Se o JR OS não responder, ou faltar a chave (JROS_FILA_TOKEN) ou o endereço, nada é publicado.

Contrato (POST em JSON para `jros.url`, cabeçalho `Authorization: Bearer <JROS_FILA_TOKEN>`):
  {"acao": "upload_url", "nome": "...", "tipoConteudo": "image/jpeg"}
      -> {"uploadUrl": "<PUT assinado>", "caminho": "instagram-fila/..."}
  {"acao": "estado"}
      -> {"controle": {"pausado": bool, "diasPermitidos": [0..6, 0 = domingo]},
          "itens": [{"idExterno", "status", "legenda", "textoStory", "agendadoPara", "trocarFoto"}]}
  {"acao": "sincronizar", "listaCompleta": true, "itens": [item, ...]}
      -> {"ok": true}
Status no JR OS: aguardando_aprovacao, aprovado, cancelado, publicado, falhou, atrasado, descartado, removido.
`agendadoPara` é o horário de Brasília sem fuso: "2026-12-26T18:30".
"""
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

PREFIXO = "jr-instagram:"

# status do piloto -> status mostrado no JR OS
STATUS_JROS = {
    "pendente": "aguardando_aprovacao",
    "aprovado": "aprovado",
    "cancelado": "cancelado",
    "publicado": "publicado",
    "erro": "falhou",
    "atrasado": "atrasado",
    "descartado": "descartado",
}
CONTEUDO = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".mp4": "video/mp4"}


class FilaIndisponivel(Exception):
    pass


class Cliente:
    def __init__(self, url: str, token: str, sessao=None):
        if not url or not token:
            raise FilaIndisponivel("fila do JR OS não configurada (falta jros.url ou JROS_FILA_TOKEN)")
        self.url, self.token = url, token
        self.http = sessao or requests.Session()

    @classmethod
    def do_ambiente(cls, cfg: dict, sessao=None):
        j = cfg.get("jros") or {}
        if not j.get("ativo"):
            raise FilaIndisponivel("fila do JR OS desligada no config.yaml")
        return cls(j.get("url", ""), os.environ.get("JROS_FILA_TOKEN", ""), sessao)

    def _chamar(self, corpo: dict) -> dict:
        try:
            r = self.http.post(self.url, json=corpo, timeout=60,
                               headers={"Authorization": f"Bearer {self.token}"})
        except requests.RequestException as e:
            raise FilaIndisponivel(f"JR OS não respondeu: {type(e).__name__}") from e
        if r.status_code != 200:
            raise FilaIndisponivel(f"JR OS respondeu {r.status_code} em '{corpo.get('acao')}'")
        try:
            return r.json()
        except ValueError as e:
            raise FilaIndisponivel("resposta do JR OS não é JSON") from e

    def estado(self) -> dict:
        return self._chamar({"acao": "estado"})

    def enviar_arquivo(self, arquivo: Path) -> str:
        tipo = CONTEUDO.get(arquivo.suffix.lower(), "application/octet-stream")
        resp = self._chamar({"acao": "upload_url", "nome": arquivo.name, "tipoConteudo": tipo})
        try:
            r = self.http.put(resp["uploadUrl"], data=arquivo.read_bytes(), headers={"Content-Type": tipo}, timeout=300)
        except requests.RequestException as e:
            raise FilaIndisponivel(f"envio do arquivo falhou: {type(e).__name__}") from e
        if r.status_code not in (200, 201):
            raise FilaIndisponivel(f"envio do arquivo respondeu {r.status_code}")
        return resp["caminho"]

    def sincronizar(self, itens: list) -> dict:
        return self._chamar({"acao": "sincronizar", "listaCompleta": True, "itens": itens})


def id_externo(post_id) -> str:
    return f"{PREFIXO}{post_id}"


def post_id(idext: str):
    if not isinstance(idext, str) or not idext.startswith(PREFIXO):
        return None
    try:
        return int(idext[len(PREFIXO):])
    except ValueError:
        return None


def formato(p) -> str:
    """Formato do post como o piloto monta: story, reel, carrossel, montagem ou foto."""
    arquivos = json.loads(p["files"] or "[]")
    if p["type"] in ("story", "reel"):
        return p["type"]
    if len(arquivos) > 1:
        return "carrossel"
    ids = json.loads(p["media_ids"] or "[]")
    return "montagem" if len(ids) > 1 else "foto"


def tipo_jros(p) -> str:
    """Tipos aceitos pelo JR OS: post, carrossel, story, reel (foto e montagem são um post de 1 imagem)."""
    f = formato(p)
    return "post" if f in ("foto", "montagem") else f


def publicacao_liberada(controle: dict, agora: datetime) -> tuple[bool, str]:
    """Pausa e dias do JR OS valem para tudo que o piloto publica. Na dúvida, não publica."""
    if not isinstance(controle, dict) or controle.get("pausado", True) is not False:
        return False, "controle do JR OS pausado"
    dias = controle.get("diasPermitidos")
    if not isinstance(dias, list):
        return False, "dias permitidos não informados pelo JR OS"
    hoje = (agora.weekday() + 1) % 7  # 0 = domingo, como no JavaScript
    if hoje not in dias:
        return False, "hoje não é dia permitido no JR OS"
    return True, ""


def itens_para_sincronizar(db, descreve, desde: date) -> list:
    """Posts do piloto a mostrar no JR OS: os que aguardam, os aprovados e os desfechos recentes."""
    itens = []
    for p in db.execute("select * from posts where status!='rascunho' and substr(scheduled_for,1,10)>=?"
                        " order by scheduled_for, id", (desde.isoformat(),)).fetchall():
        meta = json.loads(p["meta"] or "{}")
        ids = json.loads(p["media_ids"] or "[]")
        fotos = []
        for i in ids:
            m = db.execute("select * from media where id=?", (i,)).fetchone()
            if m is not None:
                fotos.append(descreve(m))
        itens.append({
            "idExterno": id_externo(p["id"]),
            "tipo": tipo_jros(p),
            "formato": formato(p),
            "agendadoPara": (p["scheduled_for"] or "")[:16],
            "legenda": p["caption"] or "",
            "textoStory": meta.get("texto_story", "") if p["type"] == "story" else "",
            "arquivos": [{"caminho": c, "tipoConteudo": CONTEUDO.get(Path(c).suffix.lower(), "")}
                         for c in meta.get("jros_caminhos", [])],
            "fotos": fotos,
            "statusRotina": STATUS_JROS.get(p["status"], p["status"]),
            "erro": (p["error"] or "")[:300],
            "igId": p["ig_id"] or "",
        })
    return itens


def enviar_arquivos_pendentes(db, cli: Cliente, desde: date, log=print):
    """Sobe para o JR OS os arquivos de posts que ainda aguardam ou estão aprovados (só os que mudaram)."""
    for p in db.execute("select * from posts where status in ('pendente','aprovado') and substr(scheduled_for,1,10)>=?",
                        (desde.isoformat(),)).fetchall():
        meta = json.loads(p["meta"] or "{}")
        arquivos = json.loads(p["files"] or "[]")
        if meta.get("jros_arquivos") == arquivos and meta.get("jros_caminhos"):
            continue
        caminhos = [cli.enviar_arquivo(Path(a)) for a in arquivos]
        meta.update(jros_arquivos=arquivos, jros_caminhos=caminhos)
        db.execute("update posts set meta=? where id=?", (json.dumps(meta, ensure_ascii=False), p["id"]))
        db.commit()
        log(f"  #{p['id']}: {len(caminhos)} arquivo(s) enviados para a fila do JR OS")


def desde_padrao(hoje: date | None = None) -> date:
    return (hoje or date.today()) - timedelta(days=2)
