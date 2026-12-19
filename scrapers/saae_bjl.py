"""
Conector SAAE Bom Jesus da Lapa (BA) — Agência Virtual (https://www.saaebjlba.com.br).

Suporta consulta por:
1) CPF/CNPJ (SAAE_DOCUMENTO ou SAAE_DOCUMENTOS separados por vírgula) — lista automaticamente
   todos os imóveis e faturas em aberto do titular (/service/aguas/debitos/meusDebitos).
2) Inscrições / Matrículas (tabela contas_unidades no Supabase e/ou SAAE_MATRICULAS no .env).

Extrai diretamente das respostas JSON do portal Posseidon (pix, barras, mesAno, vencimento,
valor, nDias, inscricao, endereco) sem gerar PDFs.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import unicodedata
from typing import Any, Callable

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from .common import (
    FaturaColetada,
    ResultadoProvider,
    UnidadeVerificada,
    extrair_linha_digitavel,
    limpar_digitos,
    normalizar_referencia,
    parse_data_br_para_iso,
    parse_valor_brl,
)

BASE_URL = "https://www.saaebjlba.com.br"
URL_ENTRAR = f"{BASE_URL}/#/agencia/entrar"
URL_MEUS_DEBITOS = f"{BASE_URL}/#/agencia/meusDebitos"
URL_SEGUNDA_VIA = f"{BASE_URL}/#/agencia/2via"


class SaaeCaptchaPendenteError(RuntimeError):
    """Indica que o reCAPTCHA do SAAE exigiu interação humana."""


def _decodificar_jwt_payload(jwt_str: str) -> dict[str, Any]:
    try:
        partes = str(jwt_str or "").split(".")
        if len(partes) < 2:
            return {}
        b64 = partes[1] + "=" * ((4 - len(partes[1]) % 4) % 4)
        raw = base64.urlsafe_b64decode(b64.encode("ascii"))
        data = json.loads(raw.decode("utf-8", "ignore"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _normalizar_fatura_saae(
    item: dict[str, Any],
    inscricao_fallback: str,
    endereco_por_inscricao: dict[str, str],
    titular_por_inscricao: dict[str, str],
    titular_fallback: str = "",
) -> FaturaColetada | None:
    inscricao = limpar_digitos(
        str(
            item.get("inscricao")
            or item.get("matricula")
            or item.get("imovel")
            or inscricao_fallback
            or ""
        )
    )
    if not inscricao:
        inscricao = str(inscricao_fallback or "SAAE").strip()

    mes_ano_raw = str(item.get("mesAno") or item.get("referencia") or item.get("competencia") or "").strip()
    referencia = normalizar_referencia(mes_ano_raw)
    if not referencia and re.fullmatch(r"\d{6}", mes_ano_raw):
        # Ex: 202611 -> 11/2026 ou 112026 -> 11/2026
        if mes_ano_raw.startswith(("20", "19")):
            referencia = f"{mes_ano_raw[4:6]}/{mes_ano_raw[0:4]}"
        else:
            referencia = f"{mes_ano_raw[0:2]}/{mes_ano_raw[2:6]}"
    if not referencia:
        referencia = mes_ano_raw or "Em aberto"

    venc_raw = str(item.get("vencimento") or item.get("dataVencimento") or "").strip()
    venc_iso = parse_data_br_para_iso(venc_raw)
    valor = parse_valor_brl(item.get("valor") or item.get("valorTotal") or item.get("total") or 0)

    n_dias = 0
    try:
        n_dias = int(item.get("nDias") or item.get("diasAtraso") or 0)
    except Exception:
        n_dias = 0

    em_protesto = bool(item.get("protesto"))
    if em_protesto:
        situacao = "Em protesto"
    elif n_dias > 0:
        situacao = f"Vencida ({n_dias}d)"
    else:
        situacao = "A vencer"

    pix = str(item.get("pix") or item.get("codigoPix") or item.get("copiaECola") or "").strip()
    barras_raw = str(item.get("barras") or item.get("codigoBarras") or item.get("linhaDigitavel") or "").strip()
    linha = extrair_linha_digitavel(barras_raw) or (barras_raw if len(limpar_digitos(barras_raw)) >= 44 else None)

    endereco = str(item.get("endereco") or endereco_por_inscricao.get(inscricao) or "").strip()
    titular = str(
        item.get("nome")
        or item.get("titular")
        or item.get("proprietario")
        or item.get("cliente")
        or titular_por_inscricao.get(inscricao)
        or titular_fallback
        or ""
    ).strip()
    erro = None
    if not pix and not linha:
        erro = "Fatura listada sem código Pix nem código de barras no portal."

    return FaturaColetada(
        provider="saae_bjl",
        tipo="agua",
        codigo_unidade=inscricao,
        numero_uc=inscricao,
        codigo_cliente=inscricao,
        endereco=endereco,
        referencia=referencia,
        vencimento=venc_iso,
        valor=valor,
        situacao=situacao,
        titular=titular,
        codigo_pix=pix,
        linha_digitavel=linha,
        erro=erro,
    )


def _executar_sessao_saae(
    page: Page,
    modo: str,  # 'documento' | 'inscricao'
    valor_identificacao: str,
    senha: str,
    headless: bool,
    log: Callable[[str], None],
) -> tuple[list[UnidadeVerificada], list[FaturaColetada]]:
    capturados_debitos: list[dict[str, Any]] = []
    capturados_imoveis: list[dict[str, Any]] = []
    login_erros: list[str] = []
    jwt_recebido = {"ok": False, "solicitar_senha": False, "endereco": "", "inscricao": "", "name": ""}

    def on_response(resp) -> None:
        url = resp.url
        if "/service/aguas" not in url:
            return
        try:
            if "/verificarLogin" in url or url.rstrip("/").endswith("/login"):
                if resp.status == 200:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("jwt"):
                        jwt_recebido["ok"] = True
                        claims = _decodificar_jwt_payload(str(data.get("jwt") or ""))
                        if claims.get("name"):
                            jwt_recebido["name"] = str(claims.get("name")).strip()
                        if claims.get("endereco"):
                            jwt_recebido["endereco"] = str(claims.get("endereco")).strip()
                        if claims.get("inscricao"):
                            jwt_recebido["inscricao"] = limpar_digitos(str(claims.get("inscricao")))
                elif resp.status >= 400:
                    txt = resp.text()[:200]
                    login_erros.append(f"HTTP {resp.status}: {txt}")
                return
            if resp.status != 200:
                return
            if "/imoveis/imoveis_cpf" in url or url.rstrip("/").endswith("/imoveis"):
                data = resp.json()
                if isinstance(data, list):
                    capturados_imoveis.extend([x for x in data if isinstance(x, dict)])
                elif isinstance(data, dict):
                    capturados_imoveis.append(data)
            elif "/debitos/meusDebitos" in url or "/debitos/" in url:
                if any(skip in url for skip in ("/print", "/simulacao", "/extrato", "/historico", "/vencidos")):
                    return
                data = resp.json()
                if isinstance(data, list):
                    capturados_debitos.extend([x for x in data if isinstance(x, dict)])
        except Exception:
            pass

    page.on("response", on_response)
    try:
        # Abre direto a rota /entrar em contexto limpo (commit evita timeout por assets lentos)
        page.goto(URL_ENTRAR, wait_until="commit", timeout=60000)

        # Aguarda o formulário de login Angular carregar (app-login-embedded na rota /entrar ou app-login no modal)
        login_root = page.locator("app-login, app-login-embedded").first
        login_root.wait_for(state="visible", timeout=60000)
        page.wait_for_timeout(1000)

        digitos = limpar_digitos(valor_identificacao)
        if modo == "documento":
            tab_cpf = login_root.locator('a.tab-link:has-text("CPF/CNPJ")').first
            if tab_cpf.count() > 0 and tab_cpf.is_visible():
                tab_cpf.click()
                page.wait_for_timeout(500)
            inp = login_root.locator('input[name="documento"]').first
            inp.wait_for(state="visible", timeout=15000)
            inp.click()
            inp.fill("")
            inp.press_sequentially(digitos, delay=40)
            page.wait_for_timeout(350)
        else:
            tab_imovel = login_root.locator('a.tab-link:has-text("IMÓVEL"), a.tab-link:has-text("Imóvel")').first
            if tab_imovel.count() > 0 and tab_imovel.is_visible():
                tab_imovel.click()
                page.wait_for_timeout(500)
            inp = login_root.locator('input[name="inscricao"]').first
            inp.wait_for(state="visible", timeout=15000)
            inp.click()
            inp.fill("")
            inp.press_sequentially(digitos, delay=40)
            page.wait_for_timeout(350)

        # Clica no botão principal do card de login (ACESSAR / Entrar)
        btn_enviar = login_root.locator("button.modern-button, button[type='submit']").first
        btn_enviar.wait_for(state="visible", timeout=10000)
        btn_enviar.click()

        # Aguarda sair de /entrar OU abrir campo de senha
        timeout_login_s = 25 if headless else 150
        inicio = time.time()
        saiu_login = False
        pediu_senha = False
        while time.time() - inicio < timeout_login_s:
            if "/entrar" not in page.url and jwt_recebido["ok"]:
                saiu_login = True
                break
            inp_senha = login_root.locator('input[name="senha"]').first
            if inp_senha.count() > 0 and inp_senha.is_visible():
                pediu_senha = True
                break
            alerta = login_root.locator("nb-alert").first
            if alerta.count() > 0 and alerta.is_visible():
                msg = (alerta.inner_text() or "").strip()
                if msg:
                    raise RuntimeError(f"SAAE recusou acesso: {msg[:120]}")
            page.wait_for_timeout(400)

        if pediu_senha:
            if not senha:
                raise RuntimeError("Esta conta do SAAE exige senha cadastrada (defina SAAE_SENHA).")
            inp_senha = login_root.locator('input[name="senha"]').first
            inp_senha.click()
            inp_senha.fill(senha)
            page.wait_for_timeout(300)
            btn_entrar = login_root.locator('button.modern-button, button:has-text("Entrar")').first
            btn_entrar.click()
            inicio2 = time.time()
            while time.time() - inicio2 < timeout_login_s:
                if "/entrar" not in page.url:
                    saiu_login = True
                    break
                alerta = login_root.locator("nb-alert").first
                if alerta.count() > 0 and alerta.is_visible():
                    msg = (alerta.inner_text() or "").strip()
                    if msg:
                        raise RuntimeError(f"SAAE recusou senha: {msg[:120]}")
                page.wait_for_timeout(400)

        if not saiu_login:
            if login_erros:
                raise RuntimeError(f"Falha ao autenticar no SAAE ({login_erros[-1][:80]}).")
            raise SaaeCaptchaPendenteError(
                "Portal do SAAE permaneceu na tela de acesso (possível desafio reCAPTCHA)."
            )

        page.wait_for_timeout(1200)

        # Vai para Meus Débitos (quando CPF/CNPJ) ou 2ª Via (quando Inscrição única)
        rota_alvo = URL_MEUS_DEBITOS if modo == "documento" else URL_SEGUNDA_VIA
        page.goto(rota_alvo, wait_until="domcontentloaded", timeout=30000)

        # Aguarda resposta de débitos ou renderização da lista/estado vazio
        espera_inicio = time.time()
        while time.time() - espera_inicio < 20:
            if capturados_debitos:
                page.wait_for_timeout(800)
                break
            vazio = page.locator(".empty-state").first
            if vazio.count() > 0 and vazio.is_visible():
                break
            page.wait_for_timeout(400)

        # Se em modo documento não carregou em meusDebitos, tenta também 2via
        if modo == "documento" and not capturados_debitos:
            page.goto(URL_SEGUNDA_VIA, wait_until="domcontentloaded", timeout=30000)
            espera2 = time.time()
            while time.time() - espera2 < 12:
                if capturados_debitos:
                    page.wait_for_timeout(600)
                    break
                vazio = page.locator(".empty-state").first
                if vazio.count() > 0 and vazio.is_visible():
                    break
                page.wait_for_timeout(400)

        # Monta mapa de endereços e titulares por inscrição a partir de /imoveis e JWT
        endereco_por_inscricao: dict[str, str] = {}
        titular_por_inscricao: dict[str, str] = {}
        titular_sessao = str(jwt_recebido.get("name") or "").strip()
        if jwt_recebido.get("inscricao") and jwt_recebido.get("endereco"):
            endereco_por_inscricao[str(jwt_recebido["inscricao"])] = str(jwt_recebido["endereco"])
        if jwt_recebido.get("inscricao") and titular_sessao:
            titular_por_inscricao[str(jwt_recebido["inscricao"])] = titular_sessao
        unidades: list[UnidadeVerificada] = []
        vistos_imoveis: set[str] = set()

        for im in capturados_imoveis:
            ins = limpar_digitos(str(im.get("inscricao") or im.get("matricula") or ""))
            end = str(im.get("endereco") or im.get("logradouro") or "").strip()
            tit = str(im.get("nome") or im.get("proprietario") or im.get("titular") or im.get("cliente") or titular_sessao or "").strip()
            if ins:
                if end:
                    endereco_por_inscricao[ins] = end
                if tit:
                    titular_por_inscricao[ins] = tit
                if ins not in vistos_imoveis:
                    vistos_imoveis.add(ins)
                    unidades.append(
                        UnidadeVerificada(
                            codigo_unidade=ins,
                            numero_uc=ins,
                            codigo_cliente=ins,
                            endereco=end,
                            titular=tit,
                            ok=True,
                        )
                    )

        # Se logou por inscrição única e /imoveis não foi disparado
        if modo == "inscricao" and digitos not in vistos_imoveis:
            unidades.append(
                UnidadeVerificada(
                    codigo_unidade=digitos,
                    numero_uc=digitos,
                    codigo_cliente=digitos,
                    endereco=endereco_por_inscricao.get(digitos, "") or str(jwt_recebido.get("endereco") or ""),
                    titular=titular_por_inscricao.get(digitos, "") or titular_sessao,
                    ok=True,
                )
            )
            vistos_imoveis.add(digitos)

        faturas: list[FaturaColetada] = []
        chaves_faturas: set[tuple[str, str]] = set()
        for raw_fat in capturados_debitos:
            fat = _normalizar_fatura_saae(
                raw_fat,
                inscricao_fallback=digitos if modo == "inscricao" else "",
                endereco_por_inscricao=endereco_por_inscricao,
                titular_por_inscricao=titular_por_inscricao,
                titular_fallback=titular_sessao,
            )
            if not fat:
                continue
            chave = (fat.codigo_unidade, fat.referencia)
            if chave in chaves_faturas:
                continue
            chaves_faturas.add(chave)
            faturas.append(fat)
            if fat.codigo_unidade not in vistos_imoveis:
                vistos_imoveis.add(fat.codigo_unidade)
                unidades.append(
                    UnidadeVerificada(
                        codigo_unidade=fat.codigo_unidade,
                        numero_uc=fat.codigo_unidade,
                        codigo_cliente=fat.codigo_unidade,
                        endereco=fat.endereco,
                        titular=fat.titular or titular_sessao,
                        ok=True,
                    )
                )

        return unidades, faturas
    finally:
        page.remove_listener("response", on_response)


def _norm_mat(val: str) -> str:
    d = limpar_digitos(val)
    return d.lstrip("0") or ("0" if d else "")


def _norm_txt(val: str) -> str:
    s = unicodedata.normalize("NFKD", str(val or "")).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-zA-Z0-9\s]", " ", s).lower()
    return re.sub(r"\s+", " ", s).strip()


def _endereco_casa_saae(endereco_real: str, padrao: str) -> bool:
    alvo = _norm_txt(endereco_real)
    if not alvo:
        return False
    stop = {"rua", "r", "av", "avenida", "travessa", "tv", "bairro", "de", "do", "da", "dos", "das", "n", "nr"}
    tokens = [t for t in _norm_txt(padrao).split() if t and t not in stop]
    if not tokens:
        return False
    aliases = {"mal": "marechal", "guaray": "guarany"}
    for tok in tokens:
        alt = aliases.get(tok, tok)
        if tok.isdigit():
            if not re.search(rf"(?<!\d){re.escape(tok)}(?!\d)", alvo):
                return False
        elif tok not in alvo and alt not in alvo:
            return False
    return True


def _parse_enderecos_saae(raw: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for bloco in re.split(r"[;\r\n]+", str(raw or "")):
        bloco = bloco.strip()
        if not bloco:
            continue
        if "=" in bloco:
            ch, ap = bloco.split("=", 1)
            if ch.strip():
                out.append((ch.strip(), ap.strip()))
        else:
            out.append((bloco, ""))
    return out


def consultar_saae_bjl(
    headless: bool = True,
    matriculas_extras: list[str] | None = None,
    documentos_extras: list[str] | None = None,
    matriculas_permitidas: list[str] | None = None,
    matriculas_bloqueadas: list[str] | None = None,
    somente_listar: bool = False,
    silencioso: bool = False,
) -> ResultadoProvider:
    resultado = ResultadoProvider(provider="saae_bjl", tipo="agua")

    def log(msg: str) -> None:
        if not silencioso:
            print(msg, flush=True)

    # Coleta documentos (CPF/CNPJ) e matrículas/inscrições de env + tabela contas_unidades
    docs_raw = ",".join(
        filter(
            None,
            [
                os.environ.get("SAAE_DOCUMENTO", ""),
                os.environ.get("SAAE_DOCUMENTOS", ""),
                os.environ.get("AGUA_LOGIN", ""),
                ",".join(documentos_extras or []),
            ],
        )
    )
    mats_raw = ",".join(
        filter(
            None,
            [
                os.environ.get("SAAE_MATRICULAS", ""),
                os.environ.get("AGUA_MATRICULAS", ""),
                ",".join(matriculas_extras or []),
            ],
        )
    )
    senha = (os.environ.get("SAAE_SENHA") or os.environ.get("AGUA_SENHA") or "").strip()

    documentos = list(dict.fromkeys([limpar_digitos(x) for x in re.split(r"[,;\s]+", docs_raw) if len(limpar_digitos(x)) in (11, 14)]))
    matriculas = list(dict.fromkeys([limpar_digitos(x) for x in re.split(r"[,;\s]+", mats_raw) if limpar_digitos(x)]))

    allow_raw = os.environ.get("SAAE_MATRICULAS_APENAS", "")
    allow_set = {_norm_mat(x) for x in re.split(r"[,;\s]+", allow_raw) if _norm_mat(x)} | {
        _norm_mat(x) for x in (matriculas_permitidas or []) if _norm_mat(x)
    }
    block_set = {_norm_mat(x) for x in (matriculas_bloqueadas or []) if _norm_mat(x)}
    if not somente_listar and block_set:
        matriculas = [m for m in matriculas if _norm_mat(m) not in block_set]
    if not somente_listar and allow_set:
        matriculas = [m for m in matriculas if _norm_mat(m) in allow_set]

    if not documentos and not matriculas:
        resultado.status = "nao_configurado"
        resultado.mensagem_erro = (
            "Configure SAAE_DOCUMENTO (CPF/CNPJ) ou cadastre matrículas de água na aba Água e Luz."
        )
        return resultado

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        unidades_por_codigo: dict[str, UnidadeVerificada] = {}
        faturas_por_chave: dict[tuple[str, str], FaturaColetada] = {}
        consultas_ok = 0
        consultas_total = len(documentos) + len(matriculas)
        captcha_ocorreu = False

        try:
            for idx, doc in enumerate(documentos, start=1):
                log(f"[SAAE BJL] Consultando titular {idx}/{len(documentos)} (CPF/CNPJ)...")
                context = browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    permissions=["clipboard-read", "clipboard-write"],
                    ignore_https_errors=True,
                )
                page = context.new_page()
                page.set_default_timeout(30000)
                try:
                    us, fats = _executar_sessao_saae(
                        page, "documento", doc, senha, headless=headless, log=log
                    )
                    consultas_ok += 1
                    for u in us:
                        unidades_por_codigo[u.codigo_unidade] = u
                    for f in fats:
                        faturas_por_chave[(f.codigo_unidade, f.referencia)] = f
                except SaaeCaptchaPendenteError as exc:
                    captcha_ocorreu = True
                    resultado.erros_unidades.append({"codigo_unidade": f"titular_{idx}", "erro": "captcha_pendente"})
                    resultado.mensagem_erro = str(exc)
                except Exception as exc:
                    if not silencioso:
                        log(f"      [ERRO SAAE titular {idx}] {type(exc).__name__}: {str(exc)[:180]}")
                    resultado.erros_unidades.append({"codigo_unidade": f"titular_{idx}", "erro": type(exc).__name__})
                finally:
                    context.close()

            # Consulta apenas matrículas que ainda não foram cobertas pelo(s) CPF/CNPJ
            mats_restantes = [m for m in matriculas if m not in unidades_por_codigo]
            for idx, mat in enumerate(mats_restantes, start=1):
                log(f"[SAAE BJL] Consultando matrícula {idx}/{len(mats_restantes)}...")
                context = browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    permissions=["clipboard-read", "clipboard-write"],
                    ignore_https_errors=True,
                )
                page = context.new_page()
                page.set_default_timeout(30000)
                try:
                    us, fats = _executar_sessao_saae(
                        page, "inscricao", mat, senha, headless=headless, log=log
                    )
                    consultas_ok += 1
                    for u in us:
                        unidades_por_codigo[u.codigo_unidade] = u
                    for f in fats:
                        faturas_por_chave[(f.codigo_unidade, f.referencia)] = f
                except SaaeCaptchaPendenteError as exc:
                    captcha_ocorreu = True
                    unidades_por_codigo[mat] = UnidadeVerificada(
                        codigo_unidade=mat, numero_uc=mat, codigo_cliente=mat, ok=False, erro="captcha_pendente"
                    )
                    resultado.erros_unidades.append({"codigo_unidade": f"matricula_{idx}", "erro": "captcha_pendente"})
                    resultado.mensagem_erro = str(exc)
                except Exception as exc:
                    if not silencioso:
                        log(f"      [ERRO SAAE matricula {idx}] {type(exc).__name__}: {str(exc)[:180]}")
                    unidades_por_codigo[mat] = UnidadeVerificada(
                        codigo_unidade=mat, numero_uc=mat, codigo_cliente=mat, ok=False, erro=type(exc).__name__
                    )
                    resultado.erros_unidades.append({"codigo_unidade": f"matricula_{idx}", "erro": type(exc).__name__})
                finally:
                    context.close()

            enderecos_permitidos = _parse_enderecos_saae(os.environ.get("SAAE_ENDERECOS_APENAS", ""))
            mats_explicitas = {_norm_mat(x) for x in matriculas}

            unidades_filtradas = list(unidades_por_codigo.values())
            faturas_filtradas = list(faturas_por_chave.values())
            if not somente_listar:
                if block_set:
                    unidades_filtradas = [u for u in unidades_filtradas if _norm_mat(u.codigo_unidade) not in block_set]
                    faturas_filtradas = [f for f in faturas_filtradas if _norm_mat(f.codigo_unidade) not in block_set]
                if allow_set or enderecos_permitidos:
                    codigos_aceitos: set[str] = set()
                    for u in unidades_filtradas:
                        nm = _norm_mat(u.codigo_unidade)
                        if (allow_set and nm in allow_set) or (nm in mats_explicitas):
                            codigos_aceitos.add(nm)
                            continue
                        for pad, ap in enderecos_permitidos:
                            if _endereco_casa_saae(u.endereco, pad):
                                if ap and not u.apelido:
                                    u.apelido = ap
                                codigos_aceitos.add(nm)
                                break
                    unidades_filtradas = [u for u in unidades_filtradas if _norm_mat(u.codigo_unidade) in codigos_aceitos]
                    faturas_filtradas = [f for f in faturas_filtradas if _norm_mat(f.codigo_unidade) in codigos_aceitos]

            resultado.unidades = unidades_filtradas
            resultado.faturas = [] if somente_listar else faturas_filtradas
            resultado.unidades_verificadas = len(resultado.unidades)

            unidades_com_pendencia = {f.codigo_unidade for f in resultado.faturas}
            resultado.unidades_em_dia = [
                u.codigo_unidade for u in resultado.unidades if u.ok and u.codigo_unidade not in unidades_com_pendencia
            ]

            if captcha_ocorreu and consultas_ok == 0:
                resultado.status = "captcha_pendente"
            elif resultado.erros_unidades and consultas_ok > 0:
                resultado.status = "parcial"
                if not resultado.mensagem_erro:
                    resultado.mensagem_erro = f"{len(resultado.erros_unidades)} consulta(s) SAAE falharam."
            elif resultado.erros_unidades and consultas_ok == 0 and consultas_total > 0:
                resultado.status = "erro"
                if not resultado.mensagem_erro:
                    resultado.mensagem_erro = "Não foi possível consultar faturas no portal do SAAE."
            else:
                resultado.status = "sucesso"
        finally:
            browser.close()

    return resultado
