"""Contratos de dados padronizados e utilitários compartilhados pelos scrapers."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any


TZ_BAHIA = timezone(timedelta(hours=-3))

STATUS_PAGOS = {
    "pago",
    "paga",
    "quitado",
    "quitada",
    "cancelado",
    "cancelada",
    "baixado",
    "baixada",
    "liquidado",
    "liquidada",
}


def agora_bahia_iso() -> str:
    return datetime.now(TZ_BAHIA).isoformat(timespec="seconds")


def carregar_env_local(base_dir: Path) -> None:
    """Carrega variáveis de .env.contas (ou .env) na raiz do projeto, se existir."""
    for nome in (".env.contas", ".env"):
        env_path = base_dir / nome
        if not env_path.exists():
            continue
        for linha in env_path.read_text(encoding="utf-8").splitlines():
            linha = linha.strip()
            if not linha or linha.startswith("#") or "=" not in linha:
                continue
            chave, valor = linha.split("=", 1)
            chave = chave.strip()
            valor = valor.strip().strip('"').strip("'")
            if chave and chave not in os.environ:
                os.environ[chave] = valor


def limpar_digitos(texto: str) -> str:
    return re.sub(r"\D", "", str(texto or ""))


def parse_valor_brl(valor: Any) -> float:
    if isinstance(valor, (int, float)):
        return round(float(valor), 2)
    s = str(valor or "").strip()
    if not s:
        return 0.0
    m = re.search(r"(\d[\d\.]*,\d{2})", s)
    if m:
        return round(float(m.group(1).replace(".", "").replace(",", ".")), 2)
    m2 = re.search(r"(\d+(?:\.\d{1,2})?)", s)
    if m2:
        return round(float(m2.group(1)), 2)
    return 0.0


def parse_data_br_para_iso(texto: str) -> str | None:
    s = str(texto or "").strip()
    if not s:
        return None
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
    m_br = re.search(r"(\d{2})/(\d{2})/(\d{4})", s)
    if m_br:
        return f"{m_br.group(3)}-{m_br.group(2)}-{m_br.group(1)}"
    return None


def normalizar_referencia(texto: str) -> str:
    """Padroniza referência para MM/AAAA quando possível (ex.: 'NOV/2026' -> '11/2026')."""
    s = str(texto or "").strip()
    if not s:
        return ""
    m_num = re.search(r"(\d{1,2})\s*[/\-]\s*(\d{4})", s)
    if m_num:
        return f"{int(m_num.group(1)):02d}/{m_num.group(2)}"
    m_inv = re.search(r"(\d{4})\s*[/\-]\s*(\d{1,2})", s)
    if m_inv:
        return f"{int(m_inv.group(2)):02d}/{m_inv.group(1)}"
    meses = {
        "JAN": "01", "FEV": "02", "MAR": "03", "ABR": "04",
        "MAI": "05", "JUN": "06", "JUL": "07", "AGO": "08",
        "SET": "09", "OUT": "10", "NOV": "11", "DEZ": "12",
    }
    m_txt = re.search(r"([A-Za-z]{3})[a-zç]*\s*[/\-]\s*(\d{2,4})", s, re.IGNORECASE)
    if m_txt:
        mes = meses.get(m_txt.group(1).upper())
        ano = m_txt.group(2)
        if len(ano) == 2:
            ano = "20" + ano
        if mes:
            return f"{mes}/{ano}"
    return s


def extrair_linha_digitavel(texto: str) -> str | None:
    """Extrai linha digitável de convênio (48 dígitos) ou boleto bancário (47 dígitos) de texto."""
    s = str(texto or "")
    # Convênio / arrecadação: 4 blocos de 11 dígitos + 1 DV (começa com 8)
    m48 = re.search(
        r"(8\d{10}[\s\-]?\d[\s.\-]+\d{11}[\s\-]?\d[\s.\-]+\d{11}[\s\-]?\d[\s.\-]+\d{11}[\s\-]?\d)",
        s,
    )
    if m48:
        dig = limpar_digitos(m48.group(1))
        if len(dig) == 48 and dig.startswith("8"):
            return f"{dig[0:11]}-{dig[11]} {dig[12:23]}-{dig[23]} {dig[24:35]}-{dig[35]} {dig[36:47]}-{dig[47]}"
    # Boleto bancário: 47 dígitos
    m47 = re.search(
        r"(\d{5}[.\s]?\d{5}[\s.\-]+\d{5}[.\s]?\d{6}[\s.\-]+\d{5}[.\s]?\d{6}[\s.\-]+\d[\s.\-]+\d{14})",
        s,
    )
    if m47:
        dig = limpar_digitos(m47.group(1))
        if len(dig) == 47 and not dig.startswith("8"):
            return f"{dig[0:5]}.{dig[5:10]} {dig[10:15]}.{dig[15:21]} {dig[21:26]}.{dig[26:32]} {dig[32]} {dig[33:47]}"
    return None


def extrair_titular_obs(obs: str) -> tuple[str, str]:
    """Separa prefixo 'Titular: Nome' do restante da observação."""
    txt = str(obs or "").strip()
    m = re.match(r"^Titular:\s*([^·|]+?)(?:\s*[·|]\s*(.*))?$", txt, re.IGNORECASE)
    if not m:
        return "", txt
    return m.group(1).strip(), (m.group(2) or "").strip()


def montar_obs_com_titular(obs_atual: str, titular: str) -> str:
    """Mantém observação manual e grava/atualiza 'Titular: Nome' sem duplicar."""
    tit_atual, resto = extrair_titular_obs(obs_atual)
    tit_final = str(titular or "").strip() or tit_atual
    if not tit_final:
        return resto
    return f"Titular: {tit_final} · {resto}" if resto else f"Titular: {tit_final}"


@dataclass
class FaturaColetada:
    provider: str
    tipo: str  # 'energia' | 'agua'
    codigo_unidade: str
    numero_uc: str
    codigo_cliente: str
    endereco: str
    referencia: str
    vencimento: str | None
    valor: float
    situacao: str
    titular: str = ""
    codigo_pix: str = ""
    linha_digitavel: str | None = None
    erro: str | None = None


@dataclass
class UnidadeVerificada:
    codigo_unidade: str
    numero_uc: str = ""
    codigo_cliente: str = ""
    endereco: str = ""
    apelido: str = ""
    titular: str = ""
    ok: bool = True
    erro: str = ""


@dataclass
class ResultadoProvider:
    provider: str
    tipo: str  # 'energia' | 'agua'
    coletado_em: str = field(default_factory=agora_bahia_iso)
    status: str = "sucesso"  # sucesso | parcial | erro | captcha_pendente | nao_configurado
    unidades_verificadas: int = 0
    faturas: list[FaturaColetada] = field(default_factory=list)
    unidades: list[UnidadeVerificada] = field(default_factory=list)
    unidades_em_dia: list[str] = field(default_factory=list)
    erros_unidades: list[dict[str, str]] = field(default_factory=list)
    mensagem_erro: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
