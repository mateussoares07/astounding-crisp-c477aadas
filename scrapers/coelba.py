"""
Conector Neoenergia Coelba (BA) — suporta MÚLTIPLAS contas Coelba, filtro por UC e/ou
por endereço (com apelido automático da planilha), sem gerar arquivos PDF/HTML/TXT.

Reaproveita o fluxo e os seletores validados em coelba_pix.py.
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from .common import (
    STATUS_PAGOS,
    FaturaColetada,
    ResultadoProvider,
    UnidadeVerificada,
    extrair_linha_digitavel,
    limpar_digitos,
    normalizar_referencia,
    parse_data_br_para_iso,
    parse_valor_brl,
)

BASE_URL = "https://agenciavirtual.neoenergia.com"
URL_LOGIN = f"{BASE_URL}/#/login"
URL_SELECIONAR_ESTADO = f"{BASE_URL}/#/home/selecionar-estado"
URL_MEUS_IMOVEIS = f"{BASE_URL}/#/home/meus-imoveis"
URL_CONSULTAR_DEBITOS = f"{BASE_URL}/#/home/servicos/consultar-debitos"


@dataclass
class RegraAlvo:
    chave: str       # UC/código cliente OU trecho de endereço normalizado
    apelido: str = ""


@dataclass
class ContaCoelbaConfig:
    cpf: str
    senha: str
    nome: str = ""
    ucs: list[str] = field(default_factory=list)
    regras_endereco: list[RegraAlvo] = field(default_factory=list)
    apelido_padrao: str = ""


def _norm_uc(val: str) -> str:
    d = limpar_digitos(val)
    return d.lstrip("0") or ("0" if d else "")


def _norm_txt(val: str) -> str:
    s = unicodedata.normalize("NFKD", str(val or "")).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-zA-Z0-9\s]", " ", s).lower()
    return re.sub(r"\s+", " ", s).strip()


def _endereco_casa(endereco_real: str, padrao: str) -> bool:
    """Verifica se todos os tokens relevantes do padrão aparecem no endereço real."""
    alvo = _norm_txt(endereco_real)
    if not alvo:
        return False
    stop = {"rua", "r", "av", "avenida", "travessa", "tv", "bairro", "de", "do", "da", "dos", "das", "n", "nr"}
    tokens = [t for t in _norm_txt(padrao).split() if t and t not in stop]
    if not tokens:
        return False
    # Aceita abreviações comuns: mal -> marechal, guaray -> guarany
    aliases = {"mal": "marechal", "guaray": "guarany"}
    for tok in tokens:
        alt = aliases.get(tok, tok)
        if tok.isdigit():
            if not re.search(rf"(?<!\d){re.escape(tok)}(?!\d)", alvo):
                return False
        elif tok not in alvo and alt not in alvo:
            return False
    return True


def _split_lista_ucs(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        itens = [str(x) for x in raw]
    else:
        itens = re.split(r"[,;\s]+", str(raw))
    return [x.strip() for x in itens if _norm_uc(x)]


def _parse_regras_endereco(raw: str | list | None) -> list[RegraAlvo]:
    """Aceita lista JSON [{"endereco": "...", "apelido": "..."}] ou string 'end=apelido;end2=apelido2'."""
    regras: list[RegraAlvo] = []
    if not raw:
        return regras
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                ch = str(item.get("endereco") or item.get("chave") or "").strip()
                ap = str(item.get("apelido") or "").strip()
                if ch:
                    regras.append(RegraAlvo(chave=ch, apelido=ap))
            elif isinstance(item, str) and item.strip():
                regras.append(RegraAlvo(chave=item.strip()))
        return regras
    for bloco in re.split(r"[;\r\n]+", str(raw)):
        bloco = bloco.strip()
        if not bloco:
            continue
        if "=" in bloco:
            ch, ap = bloco.split("=", 1)
            if ch.strip():
                regras.append(RegraAlvo(chave=ch.strip(), apelido=ap.strip()))
        else:
            regras.append(RegraAlvo(chave=bloco))
    return regras


def carregar_contas_coelba() -> list[ContaCoelbaConfig]:
    """
    Lê uma ou mais contas Coelba do ambiente:
    - COELBA_CONTAS: JSON array [{"cpf":"...","senha":"...","nome":"...","ucs":[...],"enderecos":[{"endereco":"...","apelido":"..."}],"apelido_padrao":"..."}]
    - COELBA_CPF / COELBA_SENHA (+ opcional COELBA_UCS / COELBA_ENDERECOS)
    - COELBA_CPF_1 / COELBA_SENHA_1 (+ opcional COELBA_UCS_1 / COELBA_ENDERECOS_1 / COELBA_APELIDO_1), _2, _3, ...
    """
    contas: list[ContaCoelbaConfig] = []
    cpfs_vistos: set[str] = set()

    def adicionar(
        cpf_raw: str,
        senha_raw: str,
        nome: str = "",
        ucs_raw: str | list[str] | None = None,
        ends_raw: str | list | None = None,
        apelido_padrao: str = "",
    ) -> None:
        cpf = limpar_digitos(cpf_raw)
        senha = str(senha_raw or "").strip()
        if not cpf or not senha or cpf in cpfs_vistos:
            return
        cpfs_vistos.add(cpf)
        contas.append(
            ContaCoelbaConfig(
                cpf=cpf,
                senha=senha,
                nome=str(nome or "").strip(),
                ucs=_split_lista_ucs(ucs_raw),
                regras_endereco=_parse_regras_endereco(ends_raw),
                apelido_padrao=str(apelido_padrao or "").strip(),
            )
        )

    raw_multi = (os.environ.get("COELBA_CONTAS") or "").strip()
    if raw_multi:
        if raw_multi.startswith("["):
            try:
                arr = json.loads(raw_multi)
                if isinstance(arr, list):
                    for item in arr:
                        if isinstance(item, dict):
                            adicionar(
                                str(item.get("cpf") or item.get("login") or ""),
                                str(item.get("senha") or item.get("password") or ""),
                                str(item.get("nome") or item.get("apelido") or ""),
                                item.get("ucs"),
                                item.get("enderecos"),
                                str(item.get("apelido_padrao") or ""),
                            )
            except Exception:
                pass
        else:
            for bloco in re.split(r"[\r\n;]+", raw_multi):
                bloco = bloco.strip()
                if not bloco or bloco.startswith("#"):
                    continue
                partes = bloco.split("|")
                if len(partes) >= 2:
                    ucs_txt = partes[2] if len(partes) >= 3 else ""
                    nome_txt = partes[3] if len(partes) >= 4 else ""
                    adicionar(partes[0], partes[1], nome_txt, ucs_txt)

    adicionar(
        os.environ.get("COELBA_CPF", ""),
        os.environ.get("COELBA_SENHA", ""),
        os.environ.get("COELBA_NOME", ""),
        os.environ.get("COELBA_UCS", ""),
        os.environ.get("COELBA_ENDERECOS", ""),
        os.environ.get("COELBA_APELIDO", ""),
    )

    indices = sorted(
        {
            int(m.group(1))
            for k in os.environ.keys()
            for m in [re.match(r"^COELBA_CPF_(\d+)$", k)]
            if m
        }
    )
    for idx in indices:
        adicionar(
            os.environ.get(f"COELBA_CPF_{idx}", ""),
            os.environ.get(f"COELBA_SENHA_{idx}", ""),
            os.environ.get(f"COELBA_NOME_{idx}", f"Conta {idx}"),
            os.environ.get(f"COELBA_UCS_{idx}", ""),
            os.environ.get(f"COELBA_ENDERECOS_{idx}", ""),
            os.environ.get(f"COELBA_APELIDO_{idx}", ""),
        )

    return contas


def _aguardar_carregamento(page: Page, timeout_ms: int = 30000) -> None:
    seletores_loading = [
        "text=Aguarde um instante",
        ".cdk-overlay-backdrop.cdk-overlay-dark-backdrop:has(mat-spinner)",
        "app-loading",
        ".loading-overlay",
    ]
    inicio = time.time()
    page.wait_for_timeout(350)
    while (time.time() - inicio) * 1000 < timeout_ms:
        ainda_carregando = False
        for sel in seletores_loading:
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    ainda_carregando = True
                    break
            except Exception:
                pass
        if not ainda_carregando:
            return
        page.wait_for_timeout(300)


class CaptchaPendenteError(RuntimeError):
    """Indica que o portal exigiu CAPTCHA ou bloqueio anti-bot (ex.: Akamai WAF em headless)."""


def _fazer_login(
    page: Page,
    cpf: str,
    senha: str,
    headless: bool,
    rotulo: str,
    log: Callable[[str], None],
) -> None:
    log(f"[Coelba {rotulo} 1/4] Abrindo Agência Virtual da Neoenergia...")
    resp = page.goto(URL_LOGIN, wait_until="domcontentloaded", timeout=60000)
    if resp and resp.status == 403:
        raise CaptchaPendenteError(
            "Portal da Coelba bloqueou acesso automático (HTTP 403 Akamai WAF). Execute scripts\\rodar-contas.bat no PC com navegador visível."
        )
    try:
        titulo = (page.title() or "").strip().lower()
        if "access denied" in titulo:
            raise CaptchaPendenteError(
                "Portal da Coelba bloqueou acesso automático (Access Denied). Execute scripts\\rodar-contas.bat no PC com navegador visível."
            )
    except CaptchaPendenteError:
        raise
    except Exception:
        pass

    _aguardar_carregamento(page)

    btn_login = page.get_by_role("button", name="LOGIN")
    btn_login.wait_for(state="visible", timeout=30000)
    btn_login.click()

    cpf_digitos = limpar_digitos(cpf)
    if len(cpf_digitos) < 11:
        raise RuntimeError("COELBA_CPF inválido (esperados 11 ou 14 dígitos).")

    input_cpf = page.locator("#userId")
    input_cpf.wait_for(state="visible", timeout=15000)
    page.wait_for_timeout(500)
    input_cpf.click()
    input_cpf.fill("")
    # Digitação sequencial evita bug da máscara CPF/CNPJ do Angular ao preencher 14 dígitos (CNPJ)
    input_cpf.press_sequentially(cpf_digitos, delay=45)
    page.wait_for_timeout(300)
    if limpar_digitos(input_cpf.input_value()) != cpf_digitos:
        input_cpf.click()
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        input_cpf.press_sequentially(cpf_digitos, delay=65)
        page.wait_for_timeout(300)

    input_senha = page.locator("#password")
    input_senha.click()
    input_senha.fill("")
    input_senha.press_sequentially(senha, delay=30)
    page.wait_for_timeout(400)

    btn_entrar = page.locator("button.btn-neoprimary.w-50")
    btn_entrar.wait_for(state="visible", timeout=10000)

    for _ in range(12):
        if not btn_entrar.is_disabled():
            break
        page.wait_for_timeout(500)

    if btn_entrar.is_disabled():
        raise CaptchaPendenteError(
            "Botão ENTRAR permaneceu desabilitado (possível reCAPTCHA ou validação pendente no portal)."
        )

    btn_entrar.click()

    if headless:
        log(f"[Coelba {rotulo} 2/4] Autenticando em modo headless...")
        login_timeout_s = 28
    else:
        log(f"[Coelba {rotulo} 2/4] Autenticando (se aparecer CAPTCHA, complete na janela do navegador)...")
        login_timeout_s = 180

    inicio_login = time.time()
    autenticou = False
    while time.time() - inicio_login < login_timeout_s:
        try:
            if "/login" not in (page.url or ""):
                autenticou = True
                break
            # Detecta erro explícito de senha/credencial para não ficar 3 min esperando
            snack = page.locator("simple-snack-bar, .mat-snack-bar-container, mat-dialog-container .alert-danger, mat-dialog-container mat-error").first
            if snack.count() > 0 and snack.is_visible():
                txt_err = re.sub(r"\s+", " ", (snack.inner_text() or "").strip())
                if txt_err and re.search(r"inv[aá]lid|incorret|n[aã]o encontrad|bloquead|expirad", txt_err, re.IGNORECASE):
                    raise RuntimeError(f"Coelba recusou login ({rotulo}): {txt_err[:120]}")
        except RuntimeError:
            raise
        except Exception:
            pass
        page.wait_for_timeout(500)

    if not autenticou:
        raise CaptchaPendenteError(
            "Login permaneceu na tela inicial (portal exigiu CAPTCHA ou confirmação manual)."
        )

    _aguardar_carregamento(page)

    clicou_bahia = False
    inicio_pos_login = time.time()
    while time.time() - inicio_pos_login < 60:
        url_atual = page.url
        if "selecionar-estado" in url_atual and not clicou_bahia:
            log("      Selecionando estado: Bahia (Coelba)...")
            link_bahia = page.locator('a.link-page:has-text("Bahia")').first
            link_bahia.wait_for(state="visible", timeout=20000)
            link_bahia.click()
            clicou_bahia = True
            _aguardar_carregamento(page)
            page.wait_for_timeout(500)
            continue

        if "meus-imoveis" in url_atual:
            break

        if url_atual.rstrip("/").endswith("#/home"):
            page.goto(URL_MEUS_IMOVEIS, wait_until="domcontentloaded", timeout=30000)
            _aguardar_carregamento(page)
            break

        page.wait_for_timeout(400)

    if "meus-imoveis" not in page.url:
        raise RuntimeError("Não foi possível chegar à lista de imóveis após o login na Coelba.")


def _aplicar_filtro_ligada(page: Page) -> None:
    page.locator("li.lista-ucs").first.wait_for(state="visible", timeout=60000)
    select_wrapper = page.locator("mat-form-field:has(mat-select) .mat-form-field-flex").first
    if select_wrapper.count() > 0 and select_wrapper.is_visible():
        select_wrapper.click()
    else:
        page.locator("mat-select#mat-select-0").click()

    opcao_ligada = page.locator('mat-option:has-text("Ligada")').first
    opcao_ligada.wait_for(state="visible", timeout=10000)
    opcao_ligada.click()
    _aguardar_carregamento(page)
    page.wait_for_timeout(500)


def _ir_para_pagina_ucs(page: Page, numero_pagina: int) -> None:
    if numero_pagina <= 1:
        return
    paginacao = page.locator("ul.pagination")
    if paginacao.count() == 0:
        return

    btn_pagina = paginacao.locator(f'li.page-item a.page-link:text-is("{numero_pagina}")').first
    if btn_pagina.count() > 0 and btn_pagina.is_visible():
        btn_pagina.click()
        _aguardar_carregamento(page)
        page.wait_for_timeout(400)
        return

    for _ in range(numero_pagina - 1):
        btn_next = paginacao.locator('a.page-link[aria-label="Next"]').first
        if btn_next.count() == 0:
            break
        btn_next.click()
        _aguardar_carregamento(page)
        page.wait_for_timeout(400)


def _coletar_ucs_ligadas(
    page: Page,
    rotulo: str,
    log: Callable[[str], None],
) -> list[tuple[UnidadeVerificada, int]]:
    log(f"[Coelba {rotulo} 3/4] Coletando lista de Unidades Consumidoras LIGADAS...")
    _aplicar_filtro_ligada(page)

    ucs: list[tuple[UnidadeVerificada, int]] = []
    codigos_vistos: set[str] = set()
    pagina_atual = 1

    while True:
        page.locator("li.lista-ucs").first.wait_for(state="visible", timeout=20000)
        cards = page.locator("li.lista-ucs")
        total_cards = cards.count()

        for i in range(total_cards):
            card = cards.nth(i)
            status = card.locator("span.btn-status-imovel").first.inner_text().strip()
            if status.upper() != "LIGADA":
                continue

            numero_uc = card.locator(".col-uc-numero .unidade-consumidora-value").first.inner_text().strip()
            codigo_cliente = card.locator(".col-uc-codigo .unidade-consumidora-value").first.inner_text().strip()
            endereco = re.sub(r"\s+", " ", card.locator(".endereco").first.inner_text().strip())

            chave = codigo_cliente or numero_uc
            if not chave or chave in codigos_vistos:
                continue
            codigos_vistos.add(chave)
            ucs.append(
                (
                    UnidadeVerificada(
                        codigo_unidade=chave,
                        numero_uc=numero_uc,
                        codigo_cliente=codigo_cliente,
                        endereco=endereco,
                        ok=True,
                    ),
                    pagina_atual,
                )
            )

        next_li = page.locator('ul.pagination li.page-item:has(a.page-link[aria-label="Next"])').first
        if next_li.count() == 0:
            break
        classes_next = next_li.get_attribute("class") or ""
        next_link = next_li.locator('a.page-link[aria-label="Next"]').first
        aria_disabled = (next_link.get_attribute("aria-disabled") or "").lower()
        if "disabled" in classes_next or aria_disabled == "true":
            break

        next_link.click()
        _aguardar_carregamento(page)
        page.wait_for_timeout(400)
        pagina_atual += 1

    log(f"      Encontradas {len(ucs)} unidade(s) LIGADA(s) em {pagina_atual} página(s).")
    return ucs


def _uc_corresponde_conjunto(uc: UnidadeVerificada, conjunto_norm: set[str]) -> bool:
    candidatos = {
        _norm_uc(uc.codigo_unidade),
        _norm_uc(uc.numero_uc),
        _norm_uc(uc.codigo_cliente),
    }
    candidatos.discard("")
    return bool(candidatos & conjunto_norm)


def _match_regra_endereco(uc: UnidadeVerificada, regras: list[RegraAlvo]) -> RegraAlvo | None:
    for r in regras:
        if _endereco_casa(uc.endereco, r.chave):
            return r
    return None


def _extrair_pix_do_modal(page: Page) -> str:
    modal = page.locator("#dialog-pix")
    modal.wait_for(state="visible", timeout=20000)

    pix_el = modal.locator(".caixa-qrcode-pix p.p-2").first
    pix_el.wait_for(state="visible", timeout=20000)

    codigo_pix = ""
    for _ in range(30):
        texto = pix_el.inner_text().strip()
        if texto.startswith("000201") or len(texto) > 40:
            codigo_pix = texto
            break
        page.wait_for_timeout(250)

    btn_fechar = modal.locator('button.btn-neo-outline-blue, button:has-text("Cancelar"), button:has-text("Fechar")').first
    if btn_fechar.count() > 0 and btn_fechar.is_visible():
        btn_fechar.click()
    else:
        page.keyboard.press("Escape")
    try:
        modal.wait_for(state="hidden", timeout=8000)
    except PlaywrightTimeoutError:
        page.keyboard.press("Escape")

    return codigo_pix


def _extrair_campos_header(header_text: str) -> tuple[str, str, str, str]:
    linhas = [ln.strip() for ln in header_text.splitlines() if ln.strip()]
    referencia = ""
    vencimento = ""
    valor = ""
    situacao = ""

    for idx, ln in enumerate(linhas):
        upper = ln.upper()
        prox = linhas[idx + 1] if idx + 1 < len(linhas) else ""
        if "REFERÊNCIA" in upper or "REFERENCIA" in upper:
            referencia = prox
        elif upper == "VENCIMENTO":
            vencimento = prox
        elif "VALOR" in upper:
            valor = prox
        elif "SITUAÇÃO" in upper or "SITUACAO" in upper:
            situacao = prox

    return referencia, vencimento, valor, situacao


def _consultar_faturas_uc(
    page: Page,
    uc: UnidadeVerificada,
    pagina_uc: int,
) -> list[FaturaColetada]:
    if "meus-imoveis" not in page.url:
        page.goto(URL_MEUS_IMOVEIS, wait_until="domcontentloaded", timeout=30000)
        _aguardar_carregamento(page)

    _aplicar_filtro_ligada(page)
    _ir_para_pagina_ucs(page, pagina_uc)

    alvo = uc.codigo_cliente or uc.numero_uc
    card = page.locator(f'li.lista-ucs:has-text("{alvo}")').first
    if card.count() == 0:
        page.goto(URL_MEUS_IMOVEIS, wait_until="domcontentloaded", timeout=30000)
        _aguardar_carregamento(page)
        _aplicar_filtro_ligada(page)
        card = page.locator(f'li.lista-ucs:has-text("{alvo}")').first

    card.wait_for(state="visible", timeout=20000)
    card.click()
    _aguardar_carregamento(page)

    page.wait_for_function(
        "() => window.location.hash === '#/home' || window.location.hash.startsWith('#/home/')",
        timeout=25000,
    )
    page.wait_for_timeout(500)

    link_faturas = page.get_by_text("Faturas e 2ª via de faturas").first
    if link_faturas.count() > 0 and link_faturas.is_visible():
        link_faturas.click()
    else:
        page.goto(URL_CONSULTAR_DEBITOS, wait_until="domcontentloaded", timeout=30000)

    _aguardar_carregamento(page)
    page.wait_for_timeout(800)

    headers = page.locator("mat-expansion-panel-header.box-shadow-cards:visible")
    try:
        headers.first.wait_for(state="visible", timeout=10000)
    except PlaywrightTimeoutError:
        return []

    faturas: list[FaturaColetada] = []
    qtd_faturas = headers.count()

    for i in range(qtd_faturas):
        header = headers.nth(i)
        texto_header = header.inner_text()
        ref_raw, venc_raw, val_raw, sit_raw = _extrair_campos_header(texto_header)

        if sit_raw.strip().lower() in STATUS_PAGOS:
            continue
        if not sit_raw and re.search(r"\bPago\b", texto_header, re.IGNORECASE):
            continue

        referencia = normalizar_referencia(ref_raw) or f"Fatura #{i + 1}"
        venc_iso = parse_data_br_para_iso(venc_raw)
        valor_num = parse_valor_brl(val_raw)
        situacao = sit_raw.strip() or "Em aberto"

        aria_expanded = header.get_attribute("aria-expanded")
        if aria_expanded != "true":
            header.scroll_into_view_if_needed()
            header.click()
            page.wait_for_timeout(400)

        panel = header.locator("xpath=ancestor::mat-expansion-panel[1]")
        try:
            spinner = panel.locator("mat-spinner")
            if spinner.count() > 0:
                spinner.first.wait_for(state="hidden", timeout=20000)
        except PlaywrightTimeoutError:
            pass
        _aguardar_carregamento(page)

        linha_digitavel: str | None = None
        try:
            linha_digitavel = extrair_linha_digitavel(panel.inner_text())
        except Exception:
            pass

        codigo_pix = ""
        erro_fatura: str | None = None
        pix_capturado_api: list[str] = []

        def on_response(resp) -> None:
            if "gerarPix" in resp.url and resp.status == 200:
                try:
                    data = resp.json()
                    for chave in ("dadosFatura", "pix", "qrcode", "qrCode", "emv", "codigoPix", "copiaECola"):
                        val = data.get(chave)
                        if isinstance(val, str) and val.startswith("000201"):
                            pix_capturado_api.append(val)
                        elif isinstance(val, dict):
                            for subval in val.values():
                                if isinstance(subval, str) and subval.startswith("000201"):
                                    pix_capturado_api.append(subval)
                except Exception:
                    pass

        page.on("response", on_response)
        try:
            btn_pix = panel.locator('button.pagamentos:has-text("Pix"), button:has-text("Pagamento com PIX")').first
            if btn_pix.count() > 0 and btn_pix.is_visible():
                btn_pix.scroll_into_view_if_needed()
                btn_pix.click()
                _aguardar_carregamento(page)
                codigo_pix = _extrair_pix_do_modal(page)
            else:
                btn_copiar = panel.locator('button.pagamento-pix, button:has-text("Copiar código pix")').first
                if btn_copiar.count() > 0 and btn_copiar.is_visible():
                    btn_copiar.click()
                    page.wait_for_timeout(800)
                    try:
                        clip = page.evaluate("() => navigator.clipboard.readText()")
                        if clip and clip.startswith("000201"):
                            codigo_pix = clip.strip()
                    except Exception:
                        pass

            if not codigo_pix and pix_capturado_api:
                codigo_pix = pix_capturado_api[-1]

            if not codigo_pix and not linha_digitavel:
                erro_fatura = "Botão Pix não disponível ou código não retornou."
        except Exception as exc:
            erro_fatura = f"Erro ao obter Pix: {type(exc).__name__}"
        finally:
            page.remove_listener("response", on_response)

        try:
            if header.get_attribute("aria-expanded") == "true":
                header.click()
                page.wait_for_timeout(200)
        except Exception:
            pass

        faturas.append(
            FaturaColetada(
                provider="coelba",
                tipo="energia",
                codigo_unidade=uc.codigo_unidade,
                numero_uc=uc.numero_uc,
                codigo_cliente=uc.codigo_cliente,
                endereco=uc.endereco,
                referencia=referencia,
                vencimento=venc_iso,
                valor=valor_num,
                situacao=situacao,
                titular=uc.titular,
                codigo_pix=codigo_pix,
                linha_digitavel=linha_digitavel,
                erro=erro_fatura,
            )
        )

    return faturas


def consultar_coelba(
    headless: bool = True,
    limite: int = 0,
    ucs_permitidas: list[str] | None = None,
    ucs_bloqueadas: list[str] | None = None,
    somente_listar: bool = False,
    silencioso: bool = False,
) -> ResultadoProvider:
    resultado = ResultadoProvider(provider="coelba", tipo="energia")

    def log(msg: str) -> None:
        if not silencioso:
            print(msg, flush=True)

    contas = carregar_contas_coelba()
    if not contas:
        resultado.status = "nao_configurado"
        resultado.mensagem_erro = "Credenciais COELBA_CONTAS ou COELBA_CPF/COELBA_SENHA não configuradas."
        return resultado

    global_allow = {_norm_uc(x) for x in _split_lista_ucs(os.environ.get("COELBA_UCS", ""))} | {
        _norm_uc(x) for x in (ucs_permitidas or []) if _norm_uc(x)
    }
    global_block = {_norm_uc(x) for x in (ucs_bloqueadas or []) if _norm_uc(x)}

    contas_ok = 0
    captcha_ocorreu = False
    codigos_ja_consultados: set[str] = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            for c_idx, conta in enumerate(contas, start=1):
                rotulo = f"#{c_idx}/{len(contas)}"
                context = browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    permissions=["clipboard-read", "clipboard-write"],
                )
                page = context.new_page()
                page.set_default_timeout(30000)

                try:
                    _fazer_login(page, conta.cpf, conta.senha, headless=headless, rotulo=rotulo, log=log)
                    ucs_paginadas = _coletar_ucs_ligadas(page, rotulo=rotulo, log=log)

                    allow_conta_ucs = {_norm_uc(x) for x in conta.ucs if _norm_uc(x)}
                    regras_end = conta.regras_endereco
                    tem_filtro_conta = bool(allow_conta_ucs or regras_end)

                    selecionadas: list[tuple[UnidadeVerificada, int]] = []
                    for uc, pag in ucs_paginadas:
                        if uc.codigo_unidade in codigos_ja_consultados:
                            continue
                        if conta.nome and not uc.titular:
                            uc.titular = conta.nome
                        regra_end_ok = _match_regra_endereco(uc, regras_end) if regras_end else None
                        if regra_end_ok and regra_end_ok.apelido and not uc.apelido:
                            uc.apelido = regra_end_ok.apelido
                        elif conta.apelido_padrao and not uc.apelido:
                            uc.apelido = conta.apelido_padrao

                        if not somente_listar:
                            if global_block and _uc_corresponde_conjunto(uc, global_block):
                                continue
                            if tem_filtro_conta:
                                bateu_uc = bool(allow_conta_ucs and _uc_corresponde_conjunto(uc, allow_conta_ucs))
                                bateu_end = bool(regra_end_ok)
                                if not (bateu_uc or bateu_end):
                                    continue
                            elif global_allow and not _uc_corresponde_conjunto(uc, global_allow):
                                continue
                        selecionadas.append((uc, pag))

                    if limite > 0:
                        selecionadas = selecionadas[:limite]

                    if somente_listar:
                        for uc, _ in selecionadas:
                            codigos_ja_consultados.add(uc.codigo_unidade)
                            resultado.unidades.append(uc)
                        resultado.unidades_verificadas += len(selecionadas)
                        contas_ok += 1
                        continue

                    log(
                        f"[Coelba {rotulo} 4/4] Verificando faturas de {len(selecionadas)} unidade(s) "
                        f"(de {len(ucs_paginadas)} ligada(s))..."
                    )
                    resultado.unidades_verificadas += len(selecionadas)
                    contas_ok += 1

                    for idx, (uc, pagina_uc) in enumerate(selecionadas, start=1):
                        codigos_ja_consultados.add(uc.codigo_unidade)
                        log(f"      [{rotulo} · {idx}/{len(selecionadas)}] Consultando unidade {idx}...")
                        try:
                            fats = _consultar_faturas_uc(page, uc, pagina_uc)
                            uc.ok = True
                            resultado.unidades.append(uc)
                            if fats:
                                resultado.faturas.extend(fats)
                            else:
                                resultado.unidades_em_dia.append(uc.codigo_unidade)
                        except Exception as exc:
                            uc.ok = False
                            uc.erro = type(exc).__name__
                            resultado.unidades.append(uc)
                            resultado.erros_unidades.append(
                                {"codigo_unidade": f"conta_{c_idx}_unid_{idx}", "erro": type(exc).__name__}
                            )

                except CaptchaPendenteError as exc:
                    captcha_ocorreu = True
                    resultado.erros_unidades.append(
                        {"codigo_unidade": f"conta_{c_idx}", "erro": "captcha_pendente"}
                    )
                    resultado.mensagem_erro = str(exc)
                except Exception as exc:
                    resultado.erros_unidades.append(
                        {"codigo_unidade": f"conta_{c_idx}", "erro": type(exc).__name__}
                    )
                    if not resultado.mensagem_erro:
                        resultado.mensagem_erro = f"Erro na conta Coelba {rotulo} ({type(exc).__name__})."
                finally:
                    context.close()

            if captcha_ocorreu and contas_ok == 0:
                resultado.status = "captcha_pendente"
            elif resultado.erros_unidades and contas_ok > 0:
                resultado.status = "parcial"
                if not resultado.mensagem_erro:
                    resultado.mensagem_erro = f"{len(resultado.erros_unidades)} consulta(s) falharam."
            elif resultado.erros_unidades and contas_ok == 0:
                resultado.status = "erro"
                if not resultado.mensagem_erro:
                    resultado.mensagem_erro = "Falha ao consultar contas da Coelba."
            else:
                resultado.status = "sucesso"
        finally:
            browser.close()

    return resultado
