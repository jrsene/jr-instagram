"""Fila do JR OS: o piloto prepara, o Junior decide no JR OS, e só sai o aprovado (24/12/2026)."""
import json
from datetime import datetime
from pathlib import Path

import pytest

import autopost.__main__ as m
from autopost import jros, library, publisher

QUI = datetime(2026, 12, 24, 9, 30)  # quinta-feira
CFG = {"mode": "approve", "regras": {"nota_feed": 0.75, "nota_stories": 0.6}, "jros": {"ativo": True, "url": "https://x"}}
LIBERADO = {"pausado": False, "diasPermitidos": [1, 2, 3, 4, 5]}


class FilaFake:
    def __init__(self, controle=None, itens=None, falhar=False):
        self.controle = LIBERADO if controle is None else controle
        self.itens = itens or []
        self.falhar = falhar
        self.enviados, self.sincronizados = [], []

    def estado(self):
        if self.falhar:
            raise jros.FilaIndisponivel("JR OS não respondeu")
        return {"controle": self.controle, "itens": self.itens}

    def enviar_arquivo(self, arquivo):
        self.enviados.append(arquivo.name)
        return f"instagram-fila/{arquivo.name}"

    def sincronizar(self, itens):
        self.sincronizados.append(itens)
        return {"ok": True}


class PublisherFake:
    publicados = []

    def __init__(self, cfg, root):
        pass

    def publish(self, ptype, files, caption, alt="", marcar=()):
        PublisherFake.publicados.append((ptype, caption))
        return f"ig-{len(PublisherFake.publicados)}"


@pytest.fixture
def db(tmp_path, monkeypatch):
    con = library.connect(tmp_path)
    for i, score in (("f1", 0.9), ("f2", 0.9), ("f3", 0.95)):
        con.execute("insert into media(id,path,kind,taken_at,added_at,score,ok,used_count) values(?,?,?,?,?,?,1,0)",
                    (i, f"local:{i}", "image", "2026-12-01", "2026-12-01", score))
    con.commit()
    PublisherFake.publicados = []
    monkeypatch.setattr(publisher, "Publisher", PublisherFake)
    monkeypatch.setattr(m, "datetime", type("D", (datetime,), {"now": classmethod(lambda cls, tz=None: QUI)}))
    return con


def post(db, tmp_path, status, quando="2026-12-24T09:00", tipo="feed", fotos=("f1",), legenda="Legenda", meta=None,
         sincronizado=True):
    arq = tmp_path / f"arq_{len(db.execute('select id from posts').fetchall())}.jpg"
    arq.write_bytes(b"jpg")
    if sincronizado and meta is None:  # já mostrado no JR OS numa rodada anterior
        meta = {"jros_arquivos": [str(arq)], "jros_caminhos": [f"instagram-fila/{arq.name}"]}
    db.execute("insert into posts(created_at,scheduled_for,type,status,media_ids,files,caption,meta) values(?,?,?,?,?,?,?,?)",
               ("2026-12-23", quando, tipo, status, json.dumps(list(fotos)), json.dumps([str(arq)]), legenda,
                json.dumps(meta or {})))
    db.commit()
    return db.execute("select max(id) from posts").fetchone()[0]


def item(db, pid, st, **extra):
    meta = json.loads(db.execute("select meta from posts where id=?", (pid,)).fetchone()[0] or "{}")
    return {"idExterno": f"jr-instagram:{pid}", "status": st, "arquivos": meta.get("jros_caminhos", []), **extra}


def status(db, pid):
    return db.execute("select status from posts where id=?", (pid,)).fetchone()[0]


def test_pausado_nao_publica_nada_mas_mostra_a_fila(db, tmp_path):
    pid = post(db, tmp_path, "aprovado", sincronizado=False)
    fila = FilaFake(controle={"pausado": True, "diasPermitidos": [4]}, itens=[item(db, pid, "aprovado")])
    assert m.ciclo(db, CFG, fila, agora=QUI, log=lambda *_: None) is False
    assert PublisherFake.publicados == []
    assert status(db, pid) == "pendente"  # aprovado sem o JR OS ter visto o arquivo volta para aprovação
    enviado = fila.sincronizados[0][0]
    assert enviado["idExterno"] == f"jr-instagram:{pid}" and enviado["arquivos"][0]["caminho"].startswith("instagram-fila/")
    assert fila.enviados == [Path(json.loads(db.execute("select files from posts where id=?", (pid,)).fetchone()[0])[0]).name]


def test_so_o_aprovado_e_vencido_sai_quando_liberado(db, tmp_path):
    aprovado = post(db, tmp_path, "aprovado", legenda="Sai")
    pendente = post(db, tmp_path, "pendente", legenda="Fica")
    futuro = post(db, tmp_path, "aprovado", quando="2026-12-24T18:30", legenda="Depois")
    itens = [item(db, i, s) for i, s in ((aprovado, "aprovado"), (pendente, "aguardando_aprovacao"), (futuro, "aprovado"))]
    assert m.ciclo(db, CFG, FilaFake(itens=itens), agora=QUI, log=lambda *_: None) is True
    assert PublisherFake.publicados == [("feed", "Sai")]
    assert (status(db, aprovado), status(db, pendente), status(db, futuro)) == ("publicado", "pendente", "aprovado")


def test_resultado_volta_para_o_jros(db, tmp_path):
    pid = post(db, tmp_path, "aprovado")
    fila = FilaFake(itens=[item(db, pid, "aprovado")])
    m.ciclo(db, CFG, fila, agora=QUI, log=lambda *_: None)
    assert fila.sincronizados[-1][0]["statusRotina"] == "publicado"
    assert fila.sincronizados[-1][0]["igId"] == "ig-1"


def test_aprovacao_dada_no_jros_vale_na_mesma_rodada(db, tmp_path):
    pid = post(db, tmp_path, "pendente")
    m.ciclo(db, CFG, FilaFake(itens=[item(db, pid, "aprovado")]), agora=QUI, log=lambda *_: None)
    assert status(db, pid) == "publicado"


def test_sem_aprovacao_nada_sai(db, tmp_path):
    pid = post(db, tmp_path, "pendente")
    m.ciclo(db, CFG, FilaFake(), agora=QUI, log=lambda *_: None)
    assert status(db, pid) == "pendente" and PublisherFake.publicados == []


def test_dia_nao_permitido_nao_publica(db, tmp_path):
    pid = post(db, tmp_path, "aprovado")
    fila = FilaFake(controle={"pausado": False, "diasPermitidos": [1, 2, 3]}, itens=[item(db, pid, "aprovado")])
    assert m.ciclo(db, CFG, fila, agora=QUI, log=lambda *_: None) is False
    assert PublisherFake.publicados == []


def test_jros_fora_do_ar_nao_publica(db, tmp_path):
    post(db, tmp_path, "aprovado")
    with pytest.raises(jros.FilaIndisponivel):
        m.ciclo(db, CFG, FilaFake(falhar=True), agora=QUI, log=lambda *_: None)
    assert PublisherFake.publicados == []


def test_modo_automatico_antigo_volta_para_aprovacao(db, tmp_path):
    pid = post(db, tmp_path, "pronto")
    m.ciclo(db, CFG, FilaFake(), agora=QUI, log=lambda *_: None)
    assert status(db, pid) == "pendente" and PublisherFake.publicados == []


def test_cancelar_legenda_e_horario(db, tmp_path):
    a = post(db, tmp_path, "pendente", quando="2026-12-25T18:30")
    b = post(db, tmp_path, "aprovado", quando="2026-12-25T18:30")
    itens = [{"idExterno": f"jr-instagram:{a}", "status": "aguardando_aprovacao", "legenda": "Nova legenda", "agendadoPara": "2026-12-26T10:00"},
             {"idExterno": f"jr-instagram:{b}", "status": "cancelado"}]
    m.ciclo(db, CFG, FilaFake(itens=itens), agora=QUI, log=lambda *_: None)
    pa = db.execute("select * from posts where id=?", (a,)).fetchone()
    assert pa["caption"] == "Nova legenda" and pa["scheduled_for"] == "2026-12-26T10:00" and pa["status"] == "pendente"
    assert status(db, b) == "cancelado"


def test_voltar_para_aprovacao(db, tmp_path):
    pid = post(db, tmp_path, "aprovado", quando="2026-12-25T18:30")
    m.ciclo(db, CFG, FilaFake(itens=[{"idExterno": f"jr-instagram:{pid}", "status": "aguardando_aprovacao"}]), agora=QUI, log=lambda *_: None)
    assert status(db, pid) == "pendente"


def test_horario_invalido_e_ignorado(db, tmp_path):
    pid = post(db, tmp_path, "pendente", quando="2026-12-25T18:30")
    m.aplicar_decisoes(db, CFG, [{"idExterno": f"jr-instagram:{pid}", "agendadoPara": "amanhã"}], log=lambda *_: None)
    assert db.execute("select scheduled_for from posts where id=?", (pid,)).fetchone()[0] == "2026-12-25T18:30"


def test_post_ja_publicado_nao_muda(db, tmp_path):
    pid = post(db, tmp_path, "publicado")
    m.aplicar_decisoes(db, CFG, [{"idExterno": f"jr-instagram:{pid}", "status": "cancelado", "legenda": "x"}], log=lambda *_: None)
    assert status(db, pid) == "publicado"


def test_id_de_outra_origem_e_ignorado(db, tmp_path):
    pid = post(db, tmp_path, "pendente")
    m.aplicar_decisoes(db, CFG, [{"idExterno": str(pid), "status": "aprovado"}, {"idExterno": "jr-os:1", "status": "aprovado"}], log=lambda *_: None)
    assert status(db, pid) == "pendente"


def test_trocar_foto_uma_vez_e_volta_para_aprovacao(db, tmp_path, monkeypatch):
    pid = post(db, tmp_path, "aprovado", quando="2026-12-25T18:30", fotos=("f1",))
    chamadas = []
    monkeypatch.setattr(m, "trocar", lambda db_, cfg, p, nova, antiga, log=print: chamadas.append((p, nova, antiga)))
    pedido = {"idExterno": f"jr-instagram:{pid}", "status": "aprovado", "trocarFoto": {"indice": 0, "pedidoEm": "2026-12-24T12:00"}}
    m.aplicar_decisoes(db, CFG, [pedido], log=lambda *_: None)
    m.aplicar_decisoes(db, CFG, [pedido], log=lambda *_: None)  # mesmo pedido de novo: não troca outra vez
    assert len(chamadas) == 1 and chamadas[0][0] == pid and chamadas[0][2] == "f1" and chamadas[0][1] != "f1"
    assert status(db, pid) == "pendente"


def test_reel_nao_troca_foto(db, tmp_path, monkeypatch):
    pid = post(db, tmp_path, "pendente", quando="2026-12-25T18:30", tipo="reel")
    monkeypatch.setattr(m, "trocar", lambda *a, **k: pytest.fail("não devia trocar"))
    m.aplicar_decisoes(db, CFG, [{"idExterno": f"jr-instagram:{pid}", "trocarFoto": {"indice": 0, "pedidoEm": "x"}}], log=lambda *_: None)
    assert status(db, pid) == "pendente"


def test_arquivo_igual_nao_sobe_de_novo(db, tmp_path):
    post(db, tmp_path, "pendente", quando="2026-12-25T18:30", sincronizado=False)
    fila = FilaFake()
    m.ciclo(db, CFG, fila, agora=QUI, log=lambda *_: None)
    m.ciclo(db, CFG, fila, agora=QUI, log=lambda *_: None)
    assert len(fila.enviados) == 1


def test_liberacao_na_duvida_nao_publica():
    assert jros.publicacao_liberada(None, QUI)[0] is False
    assert jros.publicacao_liberada({}, QUI)[0] is False
    assert jros.publicacao_liberada({"pausado": False}, QUI)[0] is False
    assert jros.publicacao_liberada({"pausado": "false", "diasPermitidos": [4]}, QUI)[0] is False
    assert jros.publicacao_liberada({"pausado": False, "diasPermitidos": [4]}, QUI)[0] is True


def test_cliente_sem_chave_nao_existe(monkeypatch):
    monkeypatch.delenv("JROS_FILA_TOKEN", raising=False)
    with pytest.raises(jros.FilaIndisponivel):
        jros.Cliente.do_ambiente(CFG)
    with pytest.raises(jros.FilaIndisponivel):
        jros.Cliente.do_ambiente({"jros": {"ativo": False, "url": "https://x"}})


def test_cliente_resposta_ruim_vira_indisponivel():
    class Resp:
        status_code = 500

        def json(self):
            return {}

    class Sessao:
        def post(self, *a, **k):
            return Resp()

    with pytest.raises(jros.FilaIndisponivel):
        jros.Cliente("https://x", "t", Sessao()).estado()


def test_aprovacao_de_versao_antiga_nao_vale(db, tmp_path):
    pid = post(db, tmp_path, "pendente")
    velho = {"idExterno": f"jr-instagram:{pid}", "status": "aprovado", "arquivos": ["instagram-fila/versao_antiga.jpg"]}
    m.ciclo(db, CFG, FilaFake(itens=[velho]), agora=QUI, log=lambda *_: None)
    assert status(db, pid) == "pendente" and PublisherFake.publicados == []


def test_aprovacao_antes_de_subir_o_arquivo_nao_vale(db, tmp_path):
    pid = post(db, tmp_path, "pendente", sincronizado=False)
    m.ciclo(db, CFG, FilaFake(itens=[{"idExterno": f"jr-instagram:{pid}", "status": "aprovado", "arquivos": []}]),
            agora=QUI, log=lambda *_: None)
    assert status(db, pid) == "pendente" and PublisherFake.publicados == []


def test_story_refeito_depois_de_aprovado_volta_para_aprovacao(db, tmp_path):
    pid = post(db, tmp_path, "aprovado", tipo="story", legenda="")
    it = item(db, pid, "aprovado")
    db.execute("update posts set files=? where id=?", (json.dumps([str(tmp_path / "novo.jpg")]), pid))
    db.commit()
    m.aplicar_decisoes(db, CFG, [it], log=lambda *_: None)
    assert status(db, pid) == "pendente"


def test_tipos_que_o_jros_aceita(db, tmp_path):
    foto = post(db, tmp_path, "pendente", quando="2026-12-25T18:30", fotos=("f1",))
    montagem = post(db, tmp_path, "pendente", quando="2026-12-25T18:30", fotos=("f1", "f2"))
    story = post(db, tmp_path, "pendente", quando="2026-12-25T09:00", tipo="story", legenda="")
    reel = post(db, tmp_path, "pendente", quando="2026-12-26T18:30", tipo="reel")
    fila = FilaFake(controle={"pausado": True, "diasPermitidos": []})
    m.ciclo(db, CFG, fila, agora=QUI, log=lambda *_: None)
    tipos = {i["idExterno"]: (i["tipo"], i["formato"]) for i in fila.sincronizados[0]}
    assert tipos[f"jr-instagram:{foto}"] == ("post", "foto")
    assert tipos[f"jr-instagram:{montagem}"] == ("post", "montagem")
    assert tipos[f"jr-instagram:{story}"] == ("story", "story")
    assert tipos[f"jr-instagram:{reel}"] == ("reel", "reel")
    assert all(t in ("post", "carrossel", "story", "reel") for t, _ in tipos.values())


# ---- identidade pelo GitHub Actions (sem chave colada à mão), 25/12/2026 ----

class _Resp:
    def __init__(self, code, corpo):
        self.status_code, self._c = code, corpo

    def json(self):
        if isinstance(self._c, Exception):
            raise self._c
        return self._c


class _SessaoOIDC:
    def __init__(self, resp):
        self.resp, self.pedidos, self.posts = resp, [], []

    def get(self, url, params=None, headers=None, timeout=None):
        self.pedidos.append((url, params, headers))
        return self.resp

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append(headers)
        return _Resp(200, {"controle": {"pausado": True}, "itens": []})


AMB_ACTIONS = {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://gh/token?x=1", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "pedido"}
CFG_OIDC = {"jros": {"ativo": True, "url": "https://jros", "audience": "jrobras-fila-instagram"}}


def test_sem_chave_usa_o_token_do_github_com_a_audience_certa():
    s = _SessaoOIDC(_Resp(200, {"value": "jwt-assinado"}))
    cli = jros.Cliente.do_ambiente(CFG_OIDC, sessao=s, ambiente=AMB_ACTIONS)
    cli.estado()
    assert s.pedidos[0][1] == {"audience": "jrobras-fila-instagram"}
    assert s.pedidos[0][2] == {"Authorization": "Bearer pedido"}
    assert s.posts[0] == {"Authorization": "Bearer jwt-assinado"}


def test_token_do_github_e_reaproveitado_por_4_minutos_e_renovado_depois():
    agora = [1000.0]
    s = _SessaoOIDC(_Resp(200, {"value": "jwt"}))
    t = jros.TokenOIDC("a", s, AMB_ACTIONS, relogio=lambda: agora[0])
    t(); t()
    assert len(s.pedidos) == 1
    agora[0] += 241
    t()
    assert len(s.pedidos) == 2


def test_chave_fixa_ainda_vale_quando_existe():
    s = _SessaoOIDC(_Resp(500, {}))
    cli = jros.Cliente.do_ambiente(CFG_OIDC, sessao=s, ambiente={**AMB_ACTIONS, "JROS_FILA_TOKEN": "fixa"})
    cli.estado()
    assert s.pedidos == [] and s.posts[0] == {"Authorization": "Bearer fixa"}


def test_fora_do_actions_e_sem_chave_nada_sai():
    with pytest.raises(jros.FilaIndisponivel):
        jros.Cliente.do_ambiente(CFG_OIDC, ambiente={})


@pytest.mark.parametrize("resp", [_Resp(403, {}), _Resp(200, {}), _Resp(200, ValueError("x"))])
def test_falha_ao_pedir_o_token_vira_indisponivel(resp):
    cli = jros.Cliente.do_ambiente(CFG_OIDC, sessao=_SessaoOIDC(resp), ambiente=AMB_ACTIONS)
    with pytest.raises(jros.FilaIndisponivel):
        cli.estado()


def test_workflow_pede_a_identidade_do_github():
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parent.parent / ".github/workflows/autopost.yml").read_text())
    assert wf["permissions"]["id-token"] == "write"
