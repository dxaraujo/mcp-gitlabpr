"""Servidor MCP para merge requests do GitLab: listar, obter (com diffs e aprovação), ler as conversas, criar, mesclar e fechar.

API REST v4 com personal access token (header PRIVATE-TOKEN, escopo `api`). Só usa parâmetros que já existem na
GitLab CE 10.8: autor e responsável vão por id (`author_username` é de versões novas), resolvidos por username.

Só trabalha no projeto do repositório git do workspace (`pasta`; sem ela, a pasta em que o MCP roda), pelo remote
origin ou o primeiro remote, ou no que a chamada disser em `projeto` (o remote de outro repositório do mesmo produto).
Fora de um repositório, a pessoa cola a URL do projeto no GitLab (`url_projeto`). O host precisa ser o de GITLAB_API_URL.
"""
from __future__ import annotations

import functools
import re
import ssl
import subprocess
import threading
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .config import GitlabConfig, ca_bundle, load_config

mcp = MCPServer(
    "gitlabpr",
    instructions=(
        "Merge requests (MR, o 'PR' do GitLab) só do projeto em que se está trabalhando: ele vem do remote do "
        "repositório git em `pasta` e `origem` vem da branch atual dele. Informe sempre `pasta` com o caminho absoluto "
        "da raiz do workspace. Produto em vários repositórios: informe em `projeto` o remote do repositório do MR, como "
        "está na configuração do projeto (git@host:grupo/projeto.git, https://host/grupo/projeto.git ou "
        "grupo/projeto); nunca o deduza. Se a tool disser que não achou o projeto, peça à pessoa a URL do projeto no GitLab "
        "(ex.: https://gitlab/grupo/projeto) e informe-a em `url_projeto`; nunca a deduza nem a invente. `iid` é o "
        "número do MR dentro do projeto (o !123 "
        "da tela). Autor e responsável são usernames. Liste com gitlab_listar_mrs, detalhe (e veja os diffs) com "
        "gitlab_obter_mr, crie com gitlab_criar_mr, faça o merge com gitlab_mesclar_mr e feche sem merge (o trabalho cancelado) com "
        "gitlab_fechar_mr. Comentários do revisor: "
        "gitlab_comentarios_mr (so_abertas=True traz só o que falta resolver, com arquivo e linha). Quem aprovou: "
        "gitlab_obter_mr com aprovacao=True; diga sempre a `fonte` (api = aprovação do GitLab; reacao = 👍 no MR, a "
        "convenção em GitLab sem aprovação) e nunca afirme aprovação com `aprovado_por` vazio."
    ),
)

EXPECTED = (RuntimeError, OSError, LookupError, ValueError)
TIMEOUT = 60
LIMITE_TETO = 100
DIFF_MAX = 4000
NOTA_MAX = 2000
APROVA = ("thumbsup", "+1")
ESTADOS = ("opened", "closed", "merged", "all")


def tool(fn):
    """Registra `fn` como tool (ToolError com o texto da exceção) e devolve `fn` intacta."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except EXPECTED as exc:
            raise ToolError(str(exc)) from exc

    mcp.tool()(wrapper)
    return fn


# ---------------------------------------------------------------- HTTP

class _TlsAdapter(HTTPAdapter):
    """CAs do sistema + a cadeia de GITLAB_CA_BUNDLE, se definida."""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        if ca := ca_bundle():
            ctx.load_verify_locations(ca)
        super().init_poolmanager(*args, ssl_context=ctx, **kwargs)


class GitlabSession:
    def __init__(self, cfg: GitlabConfig):
        self.cfg = cfg
        self.api = f"{cfg.url}/api/v4"
        self.session = requests.Session()
        self.session.mount("https://", _TlsAdapter())
        self.session.headers.update({"PRIVATE-TOKEN": cfg.token, "Accept": "application/json"})

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        url = self.api + path
        try:
            resp = self.session.request(method, url, timeout=TIMEOUT, **kwargs)
        except requests.exceptions.SSLError as exc:
            raise RuntimeError(
                f"Certificado do servidor não confiável em {url}. Instale a CA na máquina ou aponte GITLAB_CA_BUNDLE "
                f"para a cadeia de certificados (PEM) e reinicie o MCP. Detalhe: {exc}") from exc
        if resp.status_code == 401:
            raise RuntimeError(f"HTTP 401 em {method} {url}: token inválido ou expirado (precisa do escopo `api`).")
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status_code} em {method} {url}: {resp.text[:500].strip()}")
        return resp


_instance: GitlabSession | None = None
_lock = threading.Lock()


def get_session() -> GitlabSession:
    """Sessão única por processo; carrega as variáveis de ambiente na primeira chamada."""
    global _instance
    with _lock:
        if _instance is None:
            _instance = GitlabSession(load_config())
        return _instance


def set_session(session: GitlabSession | None) -> None:
    """Substitui a sessão global (testes)."""
    global _instance
    _instance = session


# ---------------------------------------------------------------- helpers

def _git(pasta: str | None, *args: str) -> str | None:
    """git na `pasta` do workspace; sem ela, no cwd do processo MCP (o Kiro não inicia o de um power no workspace)."""
    if pasta and not Path(pasta).is_dir():
        raise ValueError(f"`pasta` não existe: {pasta}. Informe o caminho absoluto da raiz do workspace.")
    try:
        r = subprocess.run(["git", *args], capture_output=True, text=True, timeout=10, cwd=pasta or None)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def _caminho_remoto(url: str) -> str:
    """'grupo/projeto' de https://host[/prefixo]/g/p.git, ssh://git@host:22/g/p.git ou git@host:g/p.git."""
    gitlab = urlsplit(get_session().cfg.url)
    host = urlsplit(url).hostname if "://" in url else url.partition(":")[0].rpartition("@")[2]
    if (host or "").lower() != (gitlab.hostname or "").lower():
        raise ValueError(f"O remote do repositório ({url}) não é do GitLab configurado ({get_session().cfg.url}).")
    if "://" in url:
        path = urlsplit(url).path
        prefixo = gitlab.path.rstrip("/")  # GitLab sob subcaminho (https://host/gitlab)
        if prefixo and path.startswith(prefixo + "/") and url.startswith(("http://", "https://")):
            path = path[len(prefixo):]
    else:
        path = url.partition(":")[2]
    path = path.strip("/")
    return path[:-4] if path.endswith(".git") else path


_CAMINHO = re.compile(r"[\w-][\w.-]*(?:/[\w-][\w.-]*)+")  # nenhum trecho começa por ponto: `..` não passa


def _projeto(pasta: str | None, url_projeto: str | None = None, projeto: str | None = None) -> str:
    """'grupo/projeto' do `projeto` da chamada, da URL colada pela pessoa ou do remote do git, URL-encoded para o path
    (grupo%2Fprojeto)."""
    if projeto and projeto.strip():
        if url_projeto:
            raise ValueError("Informe `projeto` ou `url_projeto`, não os dois.")
        valor = projeto.strip()
        caminho = _caminho_remoto(valor) if ":" in valor else valor.strip("/").removesuffix(".git")
        if not _CAMINHO.fullmatch(caminho):
            raise ValueError("`projeto` precisa ser o remote do repositório (git@host:grupo/projeto.git ou "
                             "https://host/grupo/projeto.git) ou grupo/projeto.")
        return quote(caminho, safe="")
    if url_projeto:
        url = url_projeto.strip()
        if not url.startswith(("https://", "http://")):
            raise ValueError(f"`url_projeto` precisa ser a URL do projeto no GitLab (https://...): {url}")
        url = url.split("/-/")[0].split("/merge_requests")[0]  # aceita a URL de um MR ou de uma página do projeto
        return quote(_caminho_remoto(url), safe="")
    remotes = (_git(pasta, "remote") or "").split()
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
    url = remote and _git(pasta, "remote", "get-url", remote)
    if not url:
        raise ValueError(f"Projeto não encontrado: {pasta or Path.cwd()} não é um repositório git com remote. Informe "
                         "em `pasta` a raiz do workspace ou peça à pessoa a URL do projeto no GitLab e informe-a em "
                         "`url_projeto`.")
    return quote(_caminho_remoto(url), safe="")


def _branch_atual(pasta: str | None) -> str:
    branch = _git(pasta, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":
        raise ValueError("Sem branch atual no git (fora de um repositório ou HEAD destacado): pergunte ao usuário a "
                         "branch de origem e informe-a em `origem`.")
    return branch


def _usuario_id(username: str) -> int:
    nome = username.strip().lstrip("@")
    users = get_session().request("GET", "/users", params={"username": nome}).json()
    if not users:
        raise LookupError(f"Usuário '{nome}' não encontrado no GitLab.")
    return users[0]["id"]


def _login(user: dict | None) -> str | None:
    return user and user.get("username")


def _resumo(mr: dict) -> dict:
    return {
        "iid": mr["iid"],
        "projeto_id": mr.get("project_id"),
        "titulo": mr.get("title"),
        "estado": mr.get("state"),
        "origem": mr.get("source_branch"),
        "destino": mr.get("target_branch"),
        "autor": _login(mr.get("author")),
        "responsavel": _login(mr.get("assignee")),
        "wip": mr.get("work_in_progress"),
        "merge_status": mr.get("merge_status"),
        "criado_em": mr.get("created_at"),
        "atualizado_em": mr.get("updated_at"),
        "url": mr.get("web_url"),
    }


def _aprovacao(base: str, autor: str | None) -> dict:
    """Quem aprovou o MR. GitLab com aprovação (EE, ou CE 13+): `/approvals`. Sem ela (a CE 10.x responde 404): o 👍
    dado no MR, que é a convenção do time. O 👍 do próprio autor não conta."""
    s = get_session()
    try:
        ap = s.request("GET", base + "/approvals").json()
        fonte, quem = "api", [{"usuario": _login(a.get("user")), "em": None} for a in ap.get("approved_by") or []]
    except RuntimeError as exc:
        if "HTTP 404" not in str(exc):
            raise
        emojis = s.request("GET", base + "/award_emoji", params={"per_page": LIMITE_TETO}).json()
        fonte, quem = "reacao", [{"usuario": _login(e.get("user")), "em": e.get("created_at")}
                                 for e in emojis if e.get("name") in APROVA]
    outros = [q for q in quem if q["usuario"] and q["usuario"] != autor]
    return {"fonte": fonte, "aprovado_por": outros, "por_outra_pessoa": bool(outros)}


def _nota(n: dict) -> dict:
    texto = n.get("body") or ""
    return {"id": n.get("id"), "autor": _login(n.get("author")), "em": n.get("created_at"), "sistema": bool(n.get("system")),
            "texto": texto[:NOTA_MAX], "texto_cortado": len(texto) > NOTA_MAX}


def _conversa(d: dict) -> dict:
    notas = d.get("notes") or []
    pos = next((n["position"] for n in notas if n.get("position")), None) or {}
    resolviveis = [n for n in notas if n.get("resolvable")]
    return {
        "id": d.get("id"),
        "resolvida": all(n.get("resolved") for n in resolviveis) if resolviveis else None,
        "resolvida_por": next((_login(n.get("resolved_by")) for n in resolviveis if n.get("resolved_by")), None),
        "arquivo": pos.get("new_path") or pos.get("old_path"),
        "linha": pos.get("new_line") or pos.get("old_line"),
        "notas": [_nota(n) for n in notas],
    }


# ---------------------------------------------------------------- tools

@tool
def gitlab_listar_mrs(pasta: str | None = None, url_projeto: str | None = None, estado: str = "opened",
                      busca: str | None = None, origem: str | None = None, destino: str | None = None,
                      autor: str | None = None, responsavel: str | None = None, limite: int = 20,
                      pagina: int = 1,
                      projeto: str | None = None) -> dict:
    """Lista merge requests do projeto do repositório git em `pasta` (caminho absoluto da raiz do workspace) ou
    de `url_projeto` (a URL do projeto no GitLab, colada pela pessoa), ou de `projeto`, em qualquer tool: o remote de
    outro repositório do mesmo produto (git@host:grupo/projeto.git, https://… ou grupo/projeto).

    estado: opened (padrão), closed, merged ou all. busca: texto no título/descrição.
    origem/destino: branches. autor/responsavel: usernames. limite ≤ 100 por página.
    """
    if estado not in ESTADOS:
        raise ValueError(f"estado inválido: '{estado}'. Use {', '.join(ESTADOS)}.")
    params = {"state": estado, "per_page": max(1, min(limite, LIMITE_TETO)), "page": max(1, pagina),
              "order_by": "updated_at", "sort": "desc"}
    if busca:
        params["search"] = busca
    if origem:
        params["source_branch"] = origem
    if destino:
        params["target_branch"] = destino
    if autor:
        params["author_id"] = _usuario_id(autor)
    if responsavel:
        params["assignee_id"] = _usuario_id(responsavel)
    resp = get_session().request("GET", f"/projects/{_projeto(pasta, url_projeto, projeto)}/merge_requests", params=params)
    return {
        "total": int(resp.headers["X-Total"]) if resp.headers.get("X-Total") else None,
        "pagina": params["page"],
        "proxima_pagina": int(resp.headers["X-Next-Page"]) if resp.headers.get("X-Next-Page") else None,
        "itens": [_resumo(mr) for mr in resp.json()],
    }


@tool
def gitlab_obter_mr(iid: int, pasta: str | None = None, url_projeto: str | None = None, diffs: bool = False,
                    aprovacao: bool = False,
                    projeto: str | None = None) -> dict:
    """Detalhes de um merge request do projeto do repositório git em `pasta` (descrição, labels, merge).
    Com diffs=True, inclui os arquivos alterados e o diff de cada um (cortado em 4000 caracteres).
    Com aprovacao=True, inclui `aprovacao`: {fonte, aprovado_por: [{usuario, em}], por_outra_pessoa}. fonte `api` é a
    aprovação do GitLab; `reacao` é o 👍 dado no MR, usado quando o GitLab não tem aprovação (CE 10.x). O 👍 do
    próprio autor não conta. `em` só vem na reação: compare com `atualizado_em` para saber se houve commit depois."""
    base = f"/projects/{_projeto(pasta, url_projeto, projeto)}/merge_requests/{int(iid)}"
    mr = get_session().request("GET", base + ("/changes" if diffs else "")).json()
    out = _resumo(mr) | {
        "descricao": mr.get("description"),
        "labels": mr.get("labels"),
        "conflitos": mr.get("has_conflicts"),
        "remover_origem": mr.get("force_remove_source_branch"),
        "mesclado_por": _login(mr.get("merged_by")),
        "mesclado_em": mr.get("merged_at"),
        "sha": mr.get("sha"),
    }
    if diffs:
        out["arquivos"] = [{
            "caminho": c.get("new_path"),
            "caminho_anterior": c.get("old_path") if c.get("renamed_file") else None,
            "novo": c.get("new_file"),
            "removido": c.get("deleted_file"),
            "diff": c.get("diff", "")[:DIFF_MAX],
            "diff_cortado": len(c.get("diff", "")) > DIFF_MAX,
        } for c in mr.get("changes", [])]
    if aprovacao:
        out["aprovacao"] = _aprovacao(base, out["autor"])
    return out


@tool
def gitlab_comentarios_mr(iid: int, pasta: str | None = None, url_projeto: str | None = None, so_abertas: bool = False,
                          autor: str | None = None, sistema: bool = False, limite: int = 50, pagina: int = 1,
                          projeto: str | None = None) -> dict:
    """Conversas (comentários) de um merge request do projeto do repositório git em `pasta`, da mais antiga para a
    mais nova. Cada conversa traz `resolvida` (None quando não é de resolver), `arquivo` e `linha` quando o comentário
    foi feito no diff, e as notas (autor, data, texto cortado em 2000 caracteres).

    so_abertas: só as conversas que ainda pedem resolução. autor: só as conversas com nota desse username.
    sistema: inclui as notas do próprio GitLab (commits adicionados, mudança de título); o padrão as esconde.
    limite ≤ 100 conversas por página; os filtros valem dentro da página.
    GitLab anterior à 10.6 não tem conversas: aí vêm os comentários soltos, sem resolução, arquivo nem linha
    (`sem_conversas: true`)."""
    base = f"/projects/{_projeto(pasta, url_projeto, projeto)}/merge_requests/{int(iid)}"
    params = {"per_page": max(1, min(limite, LIMITE_TETO)), "page": max(1, pagina)}
    s, sem_conversas = get_session(), False
    try:
        resp = s.request("GET", base + "/discussions", params=params)
        conversas = [_conversa(d) for d in resp.json()]
    except RuntimeError as exc:
        if "HTTP 404" not in str(exc):
            raise
        resp = s.request("GET", base + "/notes", params=params | {"sort": "asc", "order_by": "created_at"})
        conversas, sem_conversas = [_conversa({"id": None, "notes": [n]}) for n in resp.json()], True
    if not sistema:
        for c in conversas:
            c["notas"] = [n for n in c["notas"] if not n["sistema"]]
        conversas = [c for c in conversas if c["notas"]]
    if so_abertas:
        conversas = [c for c in conversas if c["resolvida"] is False]
    if autor:
        conversas = [c for c in conversas if any(n["autor"] == autor for n in c["notas"])]
    return {
        "pagina": params["page"],
        "proxima_pagina": int(resp.headers["X-Next-Page"]) if resp.headers.get("X-Next-Page") else None,
        "sem_conversas": sem_conversas,
        "abertas": sum(1 for c in conversas if c["resolvida"] is False),
        "conversas": conversas,
    }


@tool
def gitlab_criar_mr(titulo: str, destino: str, pasta: str | None = None, url_projeto: str | None = None,
                    origem: str | None = None, descricao: str | None = None, responsavel: str | None = None,
                    labels: list[str] | None = None, remover_origem: bool = True,
                    projeto: str | None = None) -> dict:
    """Cria um merge request de `origem` (padrão: branch atual do git) para `destino` no projeto do repositório
    git em `pasta`. A branch de origem precisa estar no GitLab (git push). responsavel: username.
    Com `projeto`, `origem` é obrigatória. remover_origem (padrão: sim): o MR já nasce com 'apagar a branch de origem após o merge' marcado; passe False para manter a branch. Falha (HTTP 409) se já existe MR aberto entre as branches."""
    if not titulo.strip():
        raise ValueError("Informe `titulo`.")
    if url_projeto and not origem:
        raise ValueError("Com `url_projeto`, pergunte ao usuário a branch de origem e informe-a em `origem`.")
    if projeto and not origem:
        raise ValueError("Com `projeto`, informe em `origem` a branch daquele repositório.")
    data = {"source_branch": origem or _branch_atual(pasta), "target_branch": destino, "title": titulo,
            "remove_source_branch": remover_origem}
    if descricao:
        data["description"] = descricao
    if responsavel:
        data["assignee_id"] = _usuario_id(responsavel)
    if labels:
        data["labels"] = ",".join(labels)
    mr = get_session().request("POST", f"/projects/{_projeto(pasta, url_projeto, projeto)}/merge_requests", json=data).json()
    return _resumo(mr)


@tool
def gitlab_mesclar_mr(iid: int, pasta: str | None = None, url_projeto: str | None = None, sha: str | None = None,
                      remover_origem: bool | None = None, mensagem: str | None = None, squash: bool | None = None,
                      mensagem_squash: str | None = None,
                      projeto: str | None = None) -> dict:
    """Faz o merge de um merge request aberto do projeto do repositório git em `pasta`. Antes confere que ele não
    está em WIP, não tem conflito e que o GitLab o considera mesclável. sha: o commit aprovado; se a branch recebeu
    commits depois, o GitLab recusa (HTTP 409). remover_origem: apaga a branch de origem (padrão: o que o MR já
    define). mensagem: do commit de merge (o método fast-forward não cria commit de merge e a ignora).
    squash: junta os commits da branch num só (padrão: o que o MR já define); recusado se o projeto não permite
    squash. mensagem_squash: a mensagem desse commit. O método de merge é do projeto (merge commit, semi-linear ou
    fast-forward) e sai em `metodo_merge`; no semi-linear e no fast-forward, a branch atrás do destino é recusada
    antes do merge: atualize-a por rebase."""
    proj = _projeto(pasta, url_projeto, projeto)
    base = f"/projects/{proj}/merge_requests/{int(iid)}"
    mr = get_session().request("GET", base, params={"include_diverged_commits_count": "true"}).json()
    if mr.get("state") != "opened":
        raise ValueError(f"MR !{iid} não está aberto (estado: {mr.get('state')}).")
    if mr.get("work_in_progress"):
        raise ValueError(f"MR !{iid} está em WIP/Draft: tire o prefixo antes do merge.")
    if mr.get("has_conflicts") or mr.get("merge_status") == "cannot_be_merged":
        raise ValueError(f"MR !{iid} tem conflito com {mr.get('target_branch')}: atualize a branch antes do merge.")
    dados = get_session().request("GET", f"/projects/{proj}").json()
    metodo = dados.get("merge_method") or "merge"
    if squash and dados.get("squash_option") == "never":
        raise ValueError("O projeto não permite squash (Settings → Merge requests → Squash commits: Do not allow).")
    atras = mr.get("diverged_commits_count")
    if metodo in ("ff", "rebase_merge") and atras:
        raise ValueError(f"MR !{iid} está {atras} commit(s) atrás de {mr.get('target_branch')} e o projeto usa "
                         f"{'fast-forward' if metodo == 'ff' else 'semi-linear'}: atualize a branch por rebase antes do merge.")
    data = {}
    if sha:
        data["sha"] = sha
    if remover_origem is not None:
        data["should_remove_source_branch"] = remover_origem
    if mensagem:
        data["merge_commit_message"] = mensagem
    if squash is not None:
        data["squash"] = squash
    if mensagem_squash:
        data["squash_commit_message"] = mensagem_squash
    mr = get_session().request("PUT", base + "/merge", json=data).json()
    return _resumo(mr) | {"mesclado_por": _login(mr.get("merged_by")), "mesclado_em": mr.get("merged_at"),
                          "sha_merge": mr.get("merge_commit_sha"), "sha_squash": mr.get("squash_commit_sha"),
                          "squash": mr.get("squash"), "metodo_merge": metodo}


@tool
def gitlab_fechar_mr(iid: int, pasta: str | None = None, url_projeto: str | None = None, comentario: str | None = None,
                     projeto: str | None = None) -> dict:
    """Fecha, sem merge, um merge request aberto do projeto do repositório git em `pasta`: o trabalho foi cancelado.
    comentario: deixado no MR antes de fechar (o motivo). A branch de origem fica: quem a apaga é a pessoa. Recusa o MR
    que não está aberto."""
    proj = _projeto(pasta, url_projeto, projeto)
    base = f"/projects/{proj}/merge_requests/{int(iid)}"
    mr = get_session().request("GET", base).json()
    if mr.get("state") != "opened":
        raise ValueError(f"MR !{iid} não está aberto (estado: {mr.get('state')}).")
    if comentario and comentario.strip():
        get_session().request("POST", base + "/notes", json={"body": comentario.strip()})
    mr = get_session().request("PUT", base, json={"state_event": "close"}).json()
    return _resumo(mr) | {"fechado_em": mr.get("closed_at") or mr.get("updated_at")}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
