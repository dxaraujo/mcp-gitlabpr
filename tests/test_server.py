import json
import subprocess

import pytest
import requests
from requests.adapters import BaseAdapter

from mcp_gitlabpr import config, server
from mcp_gitlabpr.config import GitlabConfig

API = "https://gitlab.test/api/v4"
MR = {"iid": 7, "project_id": 3, "title": "Ajuste", "state": "opened", "source_branch": "feat", "target_branch": "dev",
      "author": {"username": "joao"}, "assignee": None, "web_url": "https://gitlab.test/g/p/merge_requests/7"}


class FakeAdapter(BaseAdapter):
    """routes: {(METODO, url_sem_query): (status, body, headers?)}."""

    def __init__(self):
        super().__init__()
        self.routes = {}
        self.calls: list[requests.PreparedRequest] = []

    def send(self, request, **kwargs):
        self.calls.append(request)
        status, body, *headers = self.routes.get((request.method, request.url.split("?")[0]), (404, "not found"))
        resp = requests.Response()
        resp.status_code = status
        resp._content = json.dumps(body).encode()
        resp.headers.update(headers[0] if headers else {})
        resp.url, resp.request = request.url, request
        return resp

    def close(self):
        pass


def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)


@pytest.fixture
def fake(tmp_path_factory, monkeypatch):
    """Sessão falsa, rodando num repositório git cujo origin é o projeto g/p do GitLab de teste."""
    repo = tmp_path_factory.mktemp("repo")
    monkeypatch.chdir(repo)
    git("init", "-q", "-b", "feat")
    git("remote", "add", "origin", "git@gitlab.test:g/p.git")
    adapter = FakeAdapter()
    session = server.GitlabSession(GitlabConfig(url="https://gitlab.test", token="tok"))
    session.session.mount("https://", adapter)
    server.set_session(session)
    yield adapter
    server.set_session(None)


def test_config(monkeypatch, tmp_path):
    for k in ("GITLAB_API_URL", "GITLAB_API_TOKEN", "GITLAB_CA_BUNDLE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GITLAB_API_URL", "https://gitlab.test/api/v4/")
    with pytest.raises(ValueError, match="GITLAB_API_TOKEN"):
        config.load_config()
    monkeypatch.setenv("GITLAB_API_TOKEN", "a%b")
    assert config.load_config() == GitlabConfig(url="https://gitlab.test", token="a%b")
    monkeypatch.setenv("GITLAB_CA_BUNDLE", str(tmp_path / "x.pem"))
    with pytest.raises(ValueError, match="GITLAB_CA_BUNDLE"):
        config.load_config()
    (tmp_path / "x.pem").write_text("pem")
    assert config.ca_bundle() == tmp_path / "x.pem"


def test_listar_projeto(fake):
    fake.routes[("GET", f"{API}/users")] = (200, [{"id": 42}])
    fake.routes[("GET", f"{API}/projects/g%2Fp/merge_requests")] = (200, [MR], {"X-Total": "1"})
    out = server.gitlab_listar_mrs(autor="@joao", destino="dev", limite=500)
    req = fake.calls[-1]
    assert req.headers["PRIVATE-TOKEN"] == "tok"
    assert "author_id=42" in req.url and "target_branch=dev" in req.url and "per_page=100" in req.url
    assert out["total"] == 1 and out["proxima_pagina"] is None
    assert out["itens"][0] | {} == server._resumo(MR) and out["itens"][0]["autor"] == "joao"


def test_listar_estado_invalido(fake):
    with pytest.raises(ValueError):
        server.gitlab_listar_mrs(estado="aberto")


def test_obter_com_diffs(fake):
    change = {"new_path": "a.py", "old_path": "a.py", "diff": "x" * 5000}
    fake.routes[("GET", f"{API}/projects/g%2Fp/merge_requests/7/changes")] = (200, MR | {"changes": [change]})
    out = server.gitlab_obter_mr(7, diffs=True)
    assert out["arquivos"][0]["diff_cortado"] and len(out["arquivos"][0]["diff"]) == server.DIFF_MAX


def test_criar(fake):
    fake.routes[("GET", f"{API}/users")] = (200, [{"id": 9}])
    fake.routes[("POST", f"{API}/projects/g%2Fp/merge_requests")] = (201, MR)
    out = server.gitlab_criar_mr("Ajuste", "dev", origem="feat", responsavel="maria", labels=["a", "b"])
    assert json.loads(fake.calls[-1].body) == {"source_branch": "feat", "target_branch": "dev", "title": "Ajuste",
                                               "remove_source_branch": True, "assignee_id": 9, "labels": "a,b"}
    assert out["iid"] == 7
    server.gitlab_criar_mr("Ajuste", "dev", origem="feat", remover_origem=False)  # quem quiser manter a branch
    assert json.loads(fake.calls[-1].body)["remove_source_branch"] is False


def test_erros(fake):
    fake.routes[("GET", f"{API}/users")] = (200, [])
    with pytest.raises(LookupError):
        server.gitlab_criar_mr("t", "dev", origem="feat", responsavel="ninguem")
    fake.routes[("POST", f"{API}/projects/g%2Fp/merge_requests")] = (409, {"message": ["Another open merge request"]})
    with pytest.raises(RuntimeError, match="409"):
        server.gitlab_criar_mr("t", "dev", origem="feat")
    fake.routes[("GET", f"{API}/projects/g%2Fp/merge_requests/1")] = (401, {"message": "401 Unauthorized"})
    with pytest.raises(RuntimeError, match="token"):
        server.gitlab_obter_mr(1)


def test_mesclar(fake):
    base = f"{API}/projects/g%2Fp/merge_requests/7"
    fake.routes[("GET", base)] = (200, MR | {"merge_status": "can_be_merged"})
    fake.routes[("PUT", base + "/merge")] = (200, MR | {"state": "merged", "merged_by": {"username": "ana"},
                                                        "merge_commit_sha": "abc"})
    fake.routes[("GET", f"{API}/projects/g%2Fp")] = (200, {"merge_method": "merge"})
    out = server.gitlab_mesclar_mr(7, sha="f00", remover_origem=True)
    assert json.loads(fake.calls[-1].body) == {"sha": "f00", "should_remove_source_branch": True}
    assert out["estado"] == "merged" and out["mesclado_por"] == "ana" and out["sha_merge"] == "abc"
    assert out["metodo_merge"] == "merge"


def test_mesclar_squash_ff(fake):
    base = f"{API}/projects/g%2Fp/merge_requests/7"
    fake.routes[("GET", base)] = (200, MR | {"merge_status": "can_be_merged", "diverged_commits_count": 0})
    fake.routes[("GET", f"{API}/projects/g%2Fp")] = (200, {"merge_method": "ff", "squash_option": "default_off"})
    fake.routes[("PUT", base + "/merge")] = (200, MR | {"state": "merged", "squash": True, "squash_commit_sha": "s1",
                                                        "merge_commit_sha": None})
    out = server.gitlab_mesclar_mr(7, squash=True, mensagem_squash="FT-031: CSV (!7)")
    assert json.loads(fake.calls[-1].body) == {"squash": True, "squash_commit_message": "FT-031: CSV (!7)"}
    assert out["metodo_merge"] == "ff" and out["squash"] is True and out["sha_squash"] == "s1"


@pytest.mark.parametrize("projeto, extra, erro", [
    ({"merge_method": "ff"}, {"diverged_commits_count": 3}, "rebase"),
    ({"merge_method": "rebase_merge"}, {"diverged_commits_count": 1}, "semi-linear"),
    ({"merge_method": "merge", "squash_option": "never"}, {}, "squash")])
def test_mesclar_recusa_projeto(fake, projeto, extra, erro):
    fake.routes[("GET", f"{API}/projects/g%2Fp/merge_requests/7")] = (200, MR | {"merge_status": "can_be_merged"} | extra)
    fake.routes[("GET", f"{API}/projects/g%2Fp")] = (200, projeto)
    with pytest.raises(ValueError, match=erro):
        server.gitlab_mesclar_mr(7, squash=True)
    assert not any(c.method == "PUT" for c in fake.calls)


@pytest.mark.parametrize("extra, erro", [({"state": "merged"}, "aberto"), ({"work_in_progress": True}, "WIP"),
                                         ({"has_conflicts": True}, "conflito"),
                                         ({"merge_status": "cannot_be_merged"}, "conflito")])
def test_mesclar_recusa(fake, extra, erro):
    fake.routes[("GET", f"{API}/projects/g%2Fp/merge_requests/7")] = (200, MR | extra)
    with pytest.raises(ValueError, match=erro):
        server.gitlab_mesclar_mr(7)
    assert not any(c.method == "PUT" for c in fake.calls)


def test_fechar(fake):
    base = f"{API}/projects/g%2Fp/merge_requests/7"
    fake.routes[("GET", base)] = (200, MR)
    fake.routes[("POST", base + "/notes")] = (201, {"id": 1})
    fake.routes[("PUT", base)] = (200, MR | {"state": "closed", "closed_at": "2026-12-29T10:00:00Z"})
    out = server.gitlab_fechar_mr(7, comentario=" cancelada: fora do escopo ")
    assert [(c.method, json.loads(c.body or "null")) for c in fake.calls[1:]] == [
        ("POST", {"body": "cancelada: fora do escopo"}), ("PUT", {"state_event": "close"})]
    assert out["estado"] == "closed" and out["fechado_em"] == "2026-12-29T10:00:00Z"


@pytest.mark.parametrize("estado", ["merged", "closed"])
def test_fechar_recusa(fake, estado):
    fake.routes[("GET", f"{API}/projects/g%2Fp/merge_requests/7")] = (200, MR | {"state": estado})
    with pytest.raises(ValueError, match="não está aberto"):
        server.gitlab_fechar_mr(7, comentario="x")
    assert [c.method for c in fake.calls] == ["GET"]


@pytest.mark.parametrize("url", ["https://gitlab.test/g/sub/p.git", "git@gitlab.test:g/sub/p.git",
                                 "ssh://git@gitlab.test:2222/g/sub/p.git", "https://gitlab.test/g/sub/p"])
def test_caminho_remoto(fake, url):
    assert server._caminho_remoto(url) == "g/sub/p"


def test_caminho_remoto_subcaminho(fake):
    server.set_session(server.GitlabSession(GitlabConfig(url="https://host/gitlab", token="t")))
    assert server._caminho_remoto("https://host/gitlab/g/p.git") == "g/p"


@pytest.mark.parametrize("url", ["https://github.com/g/p.git", "git@github.com:g/p.git",
                                 "ssh://git@github.com/g/p.git"])
def test_remote_de_outro_host(fake, url):
    with pytest.raises(ValueError, match="não é do GitLab configurado"):
        server._caminho_remoto(url)


def test_projeto_e_branch_do_git(fake, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="raiz do workspace"):
        server.gitlab_listar_mrs()
    with pytest.raises(ValueError, match="pergunte ao usuário a branch"):
        server.gitlab_criar_mr("t", "dev")
    git("init", "-q", "-b", "feat")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    git("remote", "add", "origin", "git@gitlab.test:g/p.git")
    fake.routes[("POST", f"{API}/projects/g%2Fp/merge_requests")] = (201, MR)
    server.gitlab_criar_mr("t", "dev")
    assert json.loads(fake.calls[-1].body)["source_branch"] == "feat"


def test_pasta_do_workspace(fake, tmp_path, monkeypatch):
    """Com `pasta`, o projeto vem do repositório dela, não do cwd (o Kiro não inicia o MCP de um power no workspace)."""
    repo = tmp_path / "ws"
    repo.mkdir()
    monkeypatch.chdir(repo)
    git("init", "-q", "-b", "feat")
    git("remote", "add", "origin", "https://gitlab.test/outro/ws.git")
    monkeypatch.chdir(tmp_path)
    fake.routes[("GET", f"{API}/projects/outro%2Fws/merge_requests")] = (200, [])
    server.gitlab_listar_mrs(pasta=str(repo))
    assert "/projects/outro%2Fws/" in fake.calls[-1].url
    with pytest.raises(ValueError, match="não existe"):
        server.gitlab_listar_mrs(pasta=str(tmp_path / "nada"))


@pytest.mark.parametrize("url", ["https://gitlab.test/g/p", "https://gitlab.test/g/p/", "https://gitlab.test/g/p.git",
                                 "https://gitlab.test/g/p/merge_requests/7", "https://gitlab.test/g/p/-/tree/dev"])
def test_url_projeto_colada(fake, tmp_path, monkeypatch, url):
    """Fora de um repositório, a pessoa cola a URL do projeto; vale a de um MR ou de outra página dele."""
    monkeypatch.chdir(tmp_path)
    fake.routes[("GET", f"{API}/projects/g%2Fp/merge_requests")] = (200, [])
    server.gitlab_listar_mrs(url_projeto=url)
    assert "/projects/g%2Fp/merge_requests" in fake.calls[-1].url


def test_url_projeto_recusada(fake):
    for url in ("https://github.com/g/p", "g/p", "123"):
        with pytest.raises(ValueError):
            server.gitlab_listar_mrs(url_projeto=url)
    with pytest.raises(ValueError, match="branch de origem"):
        server.gitlab_criar_mr("t", "dev", url_projeto="https://gitlab.test/g/p")


def test_aprovacao_pela_api(fake):
    base = f"{API}/projects/g%2Fp/merge_requests/7"
    fake.routes[("GET", base)] = (200, MR)
    fake.routes[("GET", base + "/approvals")] = (200, {"approved_by": [{"user": {"username": "ana"}},
                                                                       {"user": {"username": "joao"}}]})
    out = server.gitlab_obter_mr(7, aprovacao=True)["aprovacao"]
    assert out == {"fonte": "api", "aprovado_por": [{"usuario": "ana", "em": None}], "por_outra_pessoa": True}
    assert "aprovacao" not in server.gitlab_obter_mr(7)


def test_aprovacao_pela_reacao_na_ce_antiga(fake):
    """Sem `/approvals` (404 na CE 10.x), vale o 👍 no MR; o do autor não conta."""
    base = f"{API}/projects/g%2Fp/merge_requests/7"
    fake.routes[("GET", base)] = (200, MR)
    fake.routes[("GET", base + "/award_emoji")] = (200, [
        {"name": "thumbsup", "user": {"username": "joao"}, "created_at": "2026-12-09T10:00:00Z"},
        {"name": "thumbsup", "user": {"username": "ana"}, "created_at": "2026-12-09T11:00:00Z"},
        {"name": "tada", "user": {"username": "bia"}, "created_at": "2026-12-09T12:00:00Z"}])
    out = server.gitlab_obter_mr(7, aprovacao=True)["aprovacao"]
    assert out == {"fonte": "reacao", "aprovado_por": [{"usuario": "ana", "em": "2026-12-09T11:00:00Z"}],
                   "por_outra_pessoa": True}
    fake.routes[("GET", base + "/award_emoji")] = (200, [{"name": "thumbsup", "user": {"username": "joao"}}])
    out = server.gitlab_obter_mr(7, aprovacao=True)["aprovacao"]
    assert out["aprovado_por"] == [] and out["por_outra_pessoa"] is False
    fake.routes[("GET", base + "/approvals")] = (500, {"message": "erro"})
    with pytest.raises(RuntimeError, match="500"):
        server.gitlab_obter_mr(7, aprovacao=True)


def _n(id, autor, texto, **extra):
    return {"id": id, "author": {"username": autor}, "body": texto, "created_at": "2026-12-09T10:00:00Z", "system": False} | extra


def test_comentarios(fake):
    base = f"{API}/projects/g%2Fp/merge_requests/7"
    fake.routes[("GET", base + "/discussions")] = (200, [
        {"id": "a1", "notes": [
            _n(1, "ana", "x" * 2500, resolvable=True, resolved=False, position={"new_path": "src/A.java", "new_line": 27}),
            _n(2, "joao", "corrigido", resolvable=True, resolved=False)]},
        {"id": "b2", "notes": [_n(3, "ana", "ok", resolvable=True, resolved=True, resolved_by={"username": "joao"},
                                  position={"old_path": "src/B.java", "old_line": 4, "new_line": None})]},
        {"id": "c3", "notes": [_n(4, "bia", "comentário solto", resolvable=False)]},
        {"id": "d4", "notes": [_n(5, "joao", "added 2 commits", system=True)]}], {"X-Next-Page": "2"})
    out = server.gitlab_comentarios_mr(7, limite=500)
    assert "per_page=100" in fake.calls[-1].url and out["proxima_pagina"] == 2 and out["sem_conversas"] is False
    assert [c["id"] for c in out["conversas"]] == ["a1", "b2", "c3"] and out["abertas"] == 1
    a, b, c = out["conversas"]
    assert (a["resolvida"], a["arquivo"], a["linha"]) == (False, "src/A.java", 27)
    assert len(a["notas"][0]["texto"]) == 2000 and a["notas"][0]["texto_cortado"] and a["notas"][1]["autor"] == "joao"
    assert (b["resolvida"], b["resolvida_por"], b["arquivo"], b["linha"]) == (True, "joao", "src/B.java", 4)
    assert c["resolvida"] is None and c["arquivo"] is None
    assert [c["id"] for c in server.gitlab_comentarios_mr(7, so_abertas=True)["conversas"]] == ["a1"]
    assert [c["id"] for c in server.gitlab_comentarios_mr(7, autor="bia")["conversas"]] == ["c3"]
    assert [c["id"] for c in server.gitlab_comentarios_mr(7, sistema=True)["conversas"]] == ["a1", "b2", "c3", "d4"]


def test_comentarios_sem_conversas(fake):
    """GitLab anterior à 10.6: sem `/discussions`, vêm as notas soltas."""
    base = f"{API}/projects/g%2Fp/merge_requests/7"
    fake.routes[("GET", base + "/notes")] = (200, [_n(1, "ana", "falta teste"), _n(2, "joao", "closed", system=True)])
    out = server.gitlab_comentarios_mr(7)
    assert out["sem_conversas"] is True and out["abertas"] == 0
    assert [(c["resolvida"], c["notas"][0]["texto"]) for c in out["conversas"]] == [(None, "falta teste")]
    assert "sort=asc" in fake.calls[-1].url


@pytest.mark.parametrize("projeto", ["git@gitlab.test:g/front.git", "ssh://git@gitlab.test:2222/g/front.git",
                                     "https://gitlab.test/g/front.git", "g/front", " /g/front.git "])
def test_projeto_de_outro_repositorio(fake, projeto):
    """O workspace é g/p; cada tool vai ao projeto da chamada, e sem `projeto` continua em g/p."""
    base = f"{API}/projects/g%2Ffront"
    mr = MR | {"merge_status": "can_be_merged"}
    fake.routes |= {("GET", base): (200, {"merge_method": "merge"}), ("GET", f"{base}/merge_requests"): (200, [MR]),
                    ("POST", f"{base}/merge_requests"): (201, MR), ("GET", f"{base}/merge_requests/7"): (200, mr),
                    ("GET", f"{base}/merge_requests/7/discussions"): (200, []),
                    ("PUT", f"{base}/merge_requests/7/merge"): (200, MR | {"state": "merged"})}
    server.gitlab_listar_mrs(projeto=projeto)
    server.gitlab_obter_mr(7, projeto=projeto)
    server.gitlab_comentarios_mr(7, projeto=projeto)
    server.gitlab_criar_mr("t", "dev", origem="feat", projeto=projeto)
    assert server.gitlab_mesclar_mr(7, projeto=projeto)["estado"] == "merged"
    assert all(c.url.startswith(base) for c in fake.calls)
    with pytest.raises(RuntimeError, match="g%2Fp/merge_requests"):
        server.gitlab_listar_mrs()


@pytest.mark.parametrize("projeto, erro", [
    ("git@outro.test:g/front.git", "não é do GitLab configurado"), ("https://outro.test/g/front", "não é do GitLab"),
    ("front", "precisa ser o remote"), ("g/../admin", "precisa ser o remote"), ("g/front?x=1", "precisa ser o remote"),
    ("https://gitlab.test/../x/y", "precisa ser o remote")])
def test_projeto_recusado(fake, projeto, erro):
    with pytest.raises(ValueError, match=erro):
        server.gitlab_listar_mrs(projeto=projeto)
    assert not fake.calls


def test_projeto_pede_origem_e_exclui_url_projeto(fake):
    with pytest.raises(ValueError, match="`origem`"):
        server.gitlab_criar_mr("t", "dev", projeto="g/front")
    with pytest.raises(ValueError, match="não os dois"):
        server.gitlab_listar_mrs(projeto="g/front", url_projeto="https://gitlab.test/g/p")
    assert not fake.calls
