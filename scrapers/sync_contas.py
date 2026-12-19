"""
Orquestrador mensal/manual de contas de consumo (Luz: Coelba + Água: SAAE Bom Jesus da Lapa).
Faz upsert idempotente direto no Supabase (contas_consumo, contas_unidades e sync_logs),
sem gerar PDFs/HTMLs/TXTs e sem imprimir dados pessoais em logs públicos.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .coelba import consultar_coelba
from .common import (
    ResultadoProvider,
    agora_bahia_iso,
    carregar_env_local,
    extrair_titular_obs,
    montar_obs_com_titular,
)
from .saae_bjl import consultar_saae_bjl

DEFAULT_SUPA_URL = "https://njxmkbottjywjggolott.supabase.co"


class SupabaseAdminClient:
    """Cliente REST minimalista (stdlib) compatível com sb_secret_*, service_role ou login JWT de admin."""

    def __init__(self, url: str, api_key: str, bearer_token: str = "") -> None:
        self.url = url.rstrip("/")
        self.api_key = api_key.strip()
        self.bearer_token = bearer_token.strip()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        elif not self.api_key.startswith("sb_"):
            headers["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            headers.update(extra)
        return headers


def autenticar_admin_supabase(url: str, publishable_key: str, email: str, senha: str) -> str:
    payload = json.dumps({"email": email, "password": senha}).encode("utf-8")
    req = urllib.request.Request(
        f"{url.rstrip('/')}/auth/v1/token?grant_type=password",
        data=payload,
        headers={"apikey": publishable_key, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
        token = str(data.get("access_token") or "").strip()
        if not token:
            raise RuntimeError("Login admin no Supabase não retornou token.")
        return token

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.url}/rest/v1/{path}",
            data=data,
            headers=self._headers(extra_headers),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", "ignore")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "ignore")[:240]
            raise RuntimeError(f"Supabase {method} {path.split('?')[0]} -> HTTP {exc.code}: {err_body}") from exc

    def select_all(self, tabela: str, filtros: str = "") -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            q = f"{tabela}?select=*&limit=1000&offset={offset}"
            if filtros:
                q += "&" + filtros
            page = self.request("GET", q) or []
            rows.extend(page)
            if len(page) < 1000:
                break
            offset += 1000
        return rows

    def insert(self, tabela: str, payload: Any, prefer: str = "return=representation") -> Any:
        return self.request("POST", tabela, body=payload, extra_headers={"Prefer": prefer})

    def update(self, tabela: str, filtro_query: str, patch: dict[str, Any]) -> Any:
        return self.request("PATCH", f"{tabela}?{filtro_query}", body=patch, extra_headers={"Prefer": "return=minimal"})


def _notificar_telegram(mensagem: str) -> None:
    token = (os.environ.get("TELEGRAM_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": mensagem,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except Exception:
        pass


def sincronizar_resultado_no_supabase(
    sb: SupabaseAdminClient,
    res: ResultadoProvider,
    origem: str,
) -> tuple[int, int]:
    """
    Faz upsert idempotente em contas_consumo, sincroniza contas_unidades (preservando apelidos)
    e registra o log da execução em sync_logs.
    Retorna (faturas_importadas_ou_atualizadas, faturas_quitadas_no_portal).
    """
    agora = res.coletado_em or agora_bahia_iso()

    # 1. Sincroniza unidades descobertas em contas_unidades (sem sobrescrever apelido/observacao)
    existentes_unidades = sb.select_all(
        "contas_unidades", f"provider=eq.{urllib.parse.quote(res.provider)}"
    )
    mapa_unidades = {str(u["codigo_unidade"]): u for u in existentes_unidades}

    for u in res.unidades:
        ex = mapa_unidades.get(u.codigo_unidade)
        if ex:
            patch_u: dict[str, Any] = {}
            if u.endereco and u.endereco != ex.get("endereco"):
                patch_u["endereco"] = u.endereco
            if u.apelido and not ex.get("apelido"):
                patch_u["apelido"] = u.apelido
            if u.titular:
                nova_obs_u = montar_obs_com_titular(str(ex.get("observacao") or ""), u.titular)
                if nova_obs_u != str(ex.get("observacao") or ""):
                    patch_u["observacao"] = nova_obs_u
            if patch_u:
                sb.update(
                    "contas_unidades",
                    f"id=eq.{urllib.parse.quote(str(ex['id']))}",
                    patch_u,
                )
                ex.update(patch_u)
        else:
            obs_u = montar_obs_com_titular("", u.titular)
            sb.insert(
                "contas_unidades",
                {
                    "provider": res.provider,
                    "tipo": res.tipo,
                    "codigo_unidade": u.codigo_unidade,
                    "apelido": u.apelido or "",
                    "endereco": u.endereco,
                    "observacao": obs_u,
                    "ativo": True,
                },
                prefer="resolution=ignore-duplicates,return=minimal",
            )
            mapa_unidades[u.codigo_unidade] = {
                "codigo_unidade": u.codigo_unidade,
                "apelido": u.apelido or "",
                "observacao": obs_u,
            }

    # 2. Upsert idempotente de faturas em contas_consumo
    existentes_contas = sb.select_all(
        "contas_consumo", f"provider=eq.{urllib.parse.quote(res.provider)}"
    )
    mapa_contas: dict[tuple[str, str], dict[str, Any]] = {
        (str(c["codigo_unidade"]), str(c["referencia"])): c for c in existentes_contas
    }

    chaves_pendentes_portal: set[tuple[str, str]] = set()
    faturas_gravadas = 0

    for fat in res.faturas:
        chave = (fat.codigo_unidade, fat.referencia)
        chaves_pendentes_portal.add(chave)
        unid_info = mapa_unidades.get(fat.codigo_unidade) or {}
        apelido_unidade = str(unid_info.get("apelido") or "")
        titular_unid, _ = extrair_titular_obs(str(unid_info.get("observacao") or ""))
        titular_fat = str(fat.titular or "").strip() or titular_unid
        ex = mapa_contas.get(chave)

        if ex:
            # Preserva sempre status PAGO (baixa manual do usuário), apelido e observação manual
            patch: dict[str, Any] = {
                "numero_uc": fat.numero_uc or ex.get("numero_uc") or "",
                "codigo_cliente": fat.codigo_cliente or ex.get("codigo_cliente") or "",
                "endereco": fat.endereco or ex.get("endereco") or "",
                "vencimento": fat.vencimento or ex.get("vencimento"),
                "valor": fat.valor,
                "situacao": fat.situacao,
                "erro": fat.erro or "",
                "ultima_sync_em": agora,
            }
            if fat.codigo_pix:
                patch["codigo_pix"] = fat.codigo_pix
            if fat.linha_digitavel:
                patch["linha_digitavel"] = fat.linha_digitavel
            if not ex.get("apelido") and apelido_unidade:
                patch["apelido"] = apelido_unidade
            if titular_fat:
                nova_obs = montar_obs_com_titular(str(ex.get("observacao") or ""), titular_fat)
                if nova_obs != str(ex.get("observacao") or ""):
                    patch["observacao"] = nova_obs
            # Se tinha sido marcada como QUITADA_PORTAL antes mas reapareceu pendente, volta a PENDENTE
            if ex.get("status") == "QUITADA_PORTAL":
                patch["status"] = "PENDENTE"
            sb.update("contas_consumo", f"id=eq.{urllib.parse.quote(str(ex['id']))}", patch)
            faturas_gravadas += 1
        else:
            sb.insert(
                "contas_consumo",
                {
                    "provider": fat.provider,
                    "tipo": fat.tipo,
                    "codigo_unidade": fat.codigo_unidade,
                    "numero_uc": fat.numero_uc,
                    "codigo_cliente": fat.codigo_cliente,
                    "apelido": apelido_unidade,
                    "endereco": fat.endereco,
                    "referencia": fat.referencia,
                    "vencimento": fat.vencimento,
                    "valor": fat.valor,
                    "situacao": fat.situacao,
                    "codigo_pix": fat.codigo_pix or "",
                    "linha_digitavel": fat.linha_digitavel or "",
                    "status": "PENDENTE",
                    "observacao": montar_obs_com_titular("", titular_fat),
                    "erro": fat.erro or "",
                    "ultima_sync_em": agora,
                },
                prefer="return=minimal",
            )
            faturas_gravadas += 1

    # 3. Reconciliação: faturas PENDENTES de unidades verificadas COM SUCESSO que sumiram do portal
    #    são marcadas como QUITADA_PORTAL (nunca mexe em PAGO manual).
    unidades_ok = {u.codigo_unidade for u in res.unidades if u.ok}
    faturas_quitadas = 0
    if unidades_ok and res.status in ("sucesso", "parcial"):
        for (cod_u, ref), ex in mapa_contas.items():
            if cod_u not in unidades_ok:
                continue
            if ex.get("status") != "PENDENTE":
                continue
            if (cod_u, ref) not in chaves_pendentes_portal:
                sb.update(
                    "contas_consumo",
                    f"id=eq.{urllib.parse.quote(str(ex['id']))}",
                    {
                        "status": "QUITADA_PORTAL",
                        "situacao": "Quitada no portal",
                        "ultima_sync_em": agora,
                    },
                )
                faturas_quitadas += 1

    # 4. Registra execução em sync_logs (sem dados sensíveis)
    sb.insert(
        "sync_logs",
        {
            "provider": res.provider,
            "tipo": res.tipo,
            "origem": origem,
            "executado_em": agora,
            "status": res.status,
            "unidades_verificadas": res.unidades_verificadas,
            "faturas_importadas": faturas_gravadas,
            "faturas_quitadas_portal": faturas_quitadas,
            "mensagem_erro": (res.mensagem_erro or "")[:300],
            "detalhes": {
                "unidades_em_dia": len(res.unidades_em_dia),
                "unidades_com_erro": len(res.erros_unidades),
            },
        },
        prefer="return=minimal",
    )

    return faturas_gravadas, faturas_quitadas


def _salvar_credencial_env_local(raiz: Path, email: str, senha: str) -> None:
    env_path = raiz / ".env.contas"
    if not env_path.exists():
        env_path.write_text(
            f"SUPA_URL={DEFAULT_SUPA_URL}\nSUPA_USER_EMAIL={email}\nSUPA_USER_PASSWORD={senha}\n",
            encoding="utf-8",
        )
        return
    txt = env_path.read_text(encoding="utf-8")
    if re.search(r"^SUPA_USER_EMAIL=", txt, re.M):
        txt = re.sub(r"^SUPA_USER_EMAIL=.*$", f"SUPA_USER_EMAIL={email}", txt, flags=re.M)
    else:
        txt = f"SUPA_USER_EMAIL={email}\n" + txt
    if re.search(r"^SUPA_USER_PASSWORD=", txt, re.M):
        txt = re.sub(r"^SUPA_USER_PASSWORD=.*$", f"SUPA_USER_PASSWORD={senha}", txt, flags=re.M)
    else:
        txt = f"SUPA_USER_PASSWORD={senha}\n" + txt
    env_path.write_text(txt, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sincroniza contas mensais de Luz (Coelba) e Água (SAAE BJL) no Supabase.")
    parser.add_argument("--provider", choices=["all", "coelba", "saae_bjl"], default="all")
    parser.add_argument("--headless", action="store_true", help="Executa navegador sem interface gráfica.")
    parser.add_argument("--origem", default="local_pc", help="Origem registrada em sync_logs (github_actions | local_pc).")
    parser.add_argument("--limite-coelba", type=int, default=0, help="Limita quantidade de UCs da Coelba (0 = todas).")
    parser.add_argument("--apenas-cadastradas", action="store_true", help="Consulta apenas UCs/matrículas ativas já cadastradas em contas_unidades.")
    parser.add_argument("--listar-unidades", action="store_true", help="Apenas lista localmente as unidades encontradas sem gravar no Supabase.")
    parser.add_argument("--notificar-sempre", action="store_true", help="Envia resumo no Telegram mesmo quando der sucesso.")
    args = parser.parse_args()

    raiz = Path(__file__).resolve().parent.parent
    carregar_env_local(raiz)

    em_ci = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
    if args.listar_unidades:
        if em_ci:
            print("ERRO: --listar-unidades é permitido apenas localmente (nunca em CI público).", file=sys.stderr)
            return 1
        provedores_list = ["coelba", "saae_bjl"] if args.provider == "all" else [args.provider]
        for prov in provedores_list:
            print(f"\n=== Unidades encontradas ({prov}) ===", flush=True)
            res = consultar_coelba(headless=args.headless, somente_listar=True) if prov == "coelba" else consultar_saae_bjl(headless=args.headless, somente_listar=True)
            print(f"Status: {res.status} | Total: {len(res.unidades)} | {res.mensagem_erro}", flush=True)
            for idx, u in enumerate(res.unidades, start=1):
                print(f"  {idx:02d}. cod={u.codigo_unidade} | uc={u.numero_uc} | end={u.endereco}", flush=True)
        return 0

    supa_url = (os.environ.get("SUPA_URL") or DEFAULT_SUPA_URL).strip()
    supa_key = (os.environ.get("SUPA_KEY") or "").strip()
    supa_email = (os.environ.get("SUPA_USER_EMAIL") or "").strip()
    supa_pass = (os.environ.get("SUPA_USER_PASSWORD") or "").strip()
    supa_pub = (os.environ.get("SUPA_PUBLISHABLE_KEY") or "sb_publishable_XBz3VVHcPYa9i36veI3z4A_VtBJGHx1").strip()

    if supa_key:
        sb = SupabaseAdminClient(supa_url, supa_key)
    elif supa_email and supa_pass:
        token = autenticar_admin_supabase(supa_url, supa_pub, supa_email, supa_pass)
        sb = SupabaseAdminClient(supa_url, supa_pub, bearer_token=token)
    elif not em_ci and sys.stdin.isatty():
        print("\n=== Configuracao unica de acesso ao site Gestao Financeira ===", flush=True)
        print("Digite seu e-mail e senha de ADMIN do proprio site (ficara salvo apenas localmente em .env.contas).", flush=True)
        email_in = input("E-mail admin do site: ").strip()
        senha_in = getpass.getpass("Senha do site: ").strip()
        if not email_in or not senha_in:
            print("ERRO: E-mail e senha sao obrigatorios.", file=sys.stderr)
            return 1
        try:
            token = autenticar_admin_supabase(supa_url, supa_pub, email_in, senha_in)
        except Exception as exc:
            print(f"ERRO: Nao foi possivel autenticar no site ({exc}).", file=sys.stderr)
            return 1
        _salvar_credencial_env_local(raiz, email_in, senha_in)
        print("Acesso validado e salvo localmente em .env.contas!\n", flush=True)
        sb = SupabaseAdminClient(supa_url, supa_pub, bearer_token=token)
    else:
        print(
            "ERRO: Defina SUPA_KEY (chave sb_secret_...) OU SUPA_USER_EMAIL + SUPA_USER_PASSWORD no .env.contas.",
            file=sys.stderr,
        )
        return 1
    apenas_ativas_coelba = args.apenas_cadastradas or os.environ.get("COELBA_APENAS_ATIVAS", "").strip().lower() in ("1", "true", "sim", "yes")
    apenas_ativas_saae = args.apenas_cadastradas or os.environ.get("SAAE_APENAS_ATIVAS", "").strip().lower() in ("1", "true", "sim", "yes")

    provedores = ["coelba", "saae_bjl"] if args.provider == "all" else [args.provider]
    resumos_tg: list[str] = []
    precisa_alerta_tg = args.notificar_sempre
    houve_falha_fatal = False

    for prov in provedores:
        print(f"=== Sincronizando provedor: {prov} ===", flush=True)
        if prov == "coelba":
            unids_coelba = sb.select_all("contas_unidades", "provider=eq.coelba")
            ativas_c = [str(u.get("codigo_unidade") or "") for u in unids_coelba if u.get("ativo") is not False and u.get("codigo_unidade")]
            bloqueadas_c = [str(u.get("codigo_unidade") or "") for u in unids_coelba if u.get("ativo") is False and u.get("codigo_unidade")]
            res = consultar_coelba(
                headless=args.headless,
                limite=args.limite_coelba,
                ucs_permitidas=ativas_c if (apenas_ativas_coelba and ativas_c) else None,
                ucs_bloqueadas=bloqueadas_c,
                silencioso=em_ci,
            )
        else:
            unids_saae = sb.select_all("contas_unidades", "provider=eq.saae_bjl")
            ativas_s = [u for u in unids_saae if u.get("ativo") is not False]
            bloqueadas_s = [str(u.get("codigo_unidade") or "") for u in unids_saae if u.get("ativo") is False and u.get("codigo_unidade")]
            mats_db = [str(u.get("codigo_unidade") or "") for u in ativas_s if u.get("codigo_unidade")]
            docs_db = [str(u.get("documento_titular") or "") for u in ativas_s if u.get("documento_titular")]
            res = consultar_saae_bjl(
                headless=args.headless,
                matriculas_extras=mats_db,
                documentos_extras=docs_db,
                matriculas_permitidas=mats_db if (apenas_ativas_saae and mats_db) else None,
                matriculas_bloqueadas=bloqueadas_s,
                silencioso=em_ci,
            )

        gravadas, quitadas = sincronizar_resultado_no_supabase(sb, res, origem=args.origem)
        # Log seguro (somente contadores e status — sem PII)
        print(
            f"[{prov}] status={res.status} unidades={res.unidades_verificadas} "
            f"faturas={gravadas} quitadas_portal={quitadas}",
            flush=True,
        )

        nome_bonito = "Luz (Coelba)" if prov == "coelba" else "Água (SAAE BJL)"
        if res.status == "captcha_pendente":
            precisa_alerta_tg = True
            resumos_tg.append(f"⚠️ <b>{nome_bonito}:</b> portal pediu CAPTCHA — rode o atalho local no PC.")
        elif res.status == "erro":
            precisa_alerta_tg = True
            houve_falha_fatal = True
            resumos_tg.append(f"❌ <b>{nome_bonito}:</b> erro na consulta ({res.mensagem_erro or 'verifique o app'}).")
        elif res.status == "nao_configurado":
            resumos_tg.append(f"ℹ️ <b>{nome_bonito}:</b> credenciais ainda não configuradas.")
        else:
            icone = "✅" if res.status == "sucesso" else "🟡"
            resumos_tg.append(
                f"{icone} <b>{nome_bonito}:</b> {res.unidades_verificadas} unid. · {gravadas} fatura(s) pendente(s) · {quitadas} quitada(s)."
            )

    if precisa_alerta_tg and resumos_tg:
        msg = "💡💧 <b>Consulta de Contas (Água e Luz)</b>\n\n" + "\n".join(resumos_tg)
        _notificar_telegram(msg)

    # Retorna 0 em captcha_pendente para não disparar e-mail de falha falsa no GitHub Actions (já registrado em sync_logs + Telegram)
    return 1 if houve_falha_fatal else 0


if __name__ == "__main__":
    sys.exit(main())
