# -*- coding: utf-8 -*-
"""
atualizador_fundamentos.py — Robô de fundamentos do Bunker (Radar Caçadores de Elite)

Baixa as demonstrações financeiras oficiais da CVM (dados abertos), filtra as
empresas do ibrx_selecao, calcula os indicadores fundamentalistas por trimestre
e grava bunker_fundamentos.csv (uma linha por ticker/período), já com as
variações ano contra ano (YoY) calculadas.

Fontes (sem chave, sem custo):
  DFP (ano fechado):  https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/DFP/DADOS/dfp_cia_aberta_AAAA.zip
  ITR (trimestres):   https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/ITR/DADOS/itr_cia_aberta_AAAA.zip

Como os períodos são montados:
  - A ITR traz, para DRE, o trimestre isolado e o acumulado do ano; usamos o
    isolado quando existe e derivamos do acumulado quando não existe.
  - O DFC da ITR é acumulado no ano: o trimestre isolado sai da subtração do
    acumulado do trimestre anterior do mesmo ano.
  - O 4º trimestre sai da DFP anual menos o acumulado de 9 meses (ITR do 3T).
  - Balanço (caixa, dívida, patrimônio líquido) é estoque na data do período,
    sem subtração.

Escala: os valores do CSV de saída estão em REAIS (a CVM publica em milhares,
coluna ESCALA_MOEDA; o robô converte). Margens e variações estão em %.

Dependências: apenas pandas e requests. Roda no GitHub Actions 1x/dia
(ver fundamentos.yml) — resultado trimestral não precisa de atualização horária.
Nenhum aluno chama a CVM: a página do Radar lê só o CSV pronto, com cache.
"""

import io
import os
import re
import sys
import unicodedata
import zipfile
from datetime import date

import pandas as pd
import requests

try:
    from config_ativos import ibrx_selecao
except ImportError:
    print("Aviso: config_ativos.py não encontrado; usando só o mapa de fundamentos.")
    ibrx_selecao = []

from config_fundamentos import MAPA_TICKER_CVM

BASE_CVM = "https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC"
ARQUIVO_SAIDA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bunker_fundamentos.csv")
ANOS_HISTORICO = 3  # ITR do ano atual e dos 2 anteriores; DFP dos 3 anos anteriores

ESCALAS = {"UNIDADE": 1.0, "MIL": 1_000.0, "MILHAO": 1_000_000.0, "MILHÃO": 1_000_000.0,
           "BILHAO": 1_000_000_000.0, "BILHÃO": 1_000_000_000.0}

COLUNAS = ["CNPJ_CIA", "DT_REFER", "VERSAO", "DENOM_CIA", "CD_CVM", "ESCALA_MOEDA",
           "ORDEM_EXERC", "DT_FIM_EXERC", "CD_CONTA", "DS_CONTA", "VL_CONTA"]


def log(msg, erro=False):
    print(f"{'❌ ERRO' if erro else '✅'} {msg}", flush=True)


def _norm(texto):
    sem = unicodedata.normalize("NFKD", str(texto)).encode("ASCII", "ignore").decode("ASCII")
    return re.sub(r"\s+", " ", sem.lower()).strip()


# ---------------------------------------------------------------------------
# Download e leitura dos CSVs da CVM
# ---------------------------------------------------------------------------
def baixar_zip(tipo, ano):
    """tipo: 'DFP' ou 'ITR'. Devolve ZipFile ou None (ano ainda sem arquivo)."""
    url = f"{BASE_CVM}/{tipo}/DADOS/{tipo.lower()}_cia_aberta_{ano}.zip"
    try:
        r = requests.get(url, timeout=120)
        if r.status_code != 200 or len(r.content) < 10_000:
            log(f"{tipo} {ano}: indisponível (HTTP {r.status_code})")
            return None
        log(f"{tipo} {ano}: {len(r.content) / 1e6:.1f} MB baixados")
        return zipfile.ZipFile(io.BytesIO(r.content))
    except Exception as e:
        log(f"Falha ao baixar {tipo} {ano}: {e}", erro=True)
        return None


def ler_demonstracao(zf, tipo, demonstracao, ano, cnpjs):
    """Lê um CSV consolidado do zip, já filtrado pelas empresas de interesse.

    Algumas companhias (ex.: ABC Brasil, Assaí, Bradespar, Sanepar) só
    publicam a demonstração individual; para essas, usa o arquivo _ind.
    """
    def _ler(sufixo, alvos):
        nome = f"{tipo.lower()}_cia_aberta_{demonstracao}_{sufixo}_{ano}.csv"
        if nome not in zf.namelist() or not alvos:
            return pd.DataFrame()
        with zf.open(nome) as f:
            d = pd.read_csv(f, sep=";", encoding="latin-1", dtype=str, low_memory=False)
        return d[d["CNPJ_CIA"].isin(alvos) & (d["ORDEM_EXERC"] == "ÚLTIMO")].copy()

    df = _ler("con", cnpjs)
    faltantes = set(cnpjs) - set(df["CNPJ_CIA"]) if not df.empty else set(cnpjs)
    if faltantes:
        ind = _ler("ind", faltantes)
        if not ind.empty:
            df = pd.concat([df, ind], ignore_index=True) if not df.empty else ind
    if df.empty:
        return df
    if "DT_INI_EXERC" not in df.columns:
        df["DT_INI_EXERC"] = ""
    df["VL"] = pd.to_numeric(df["VL_CONTA"], errors="coerce") * df["ESCALA_MOEDA"].map(ESCALAS).fillna(1.0)
    df["DS_NORM"] = df["DS_CONTA"].map(_norm)
    # Reapresentação: fica só a maior VERSAO de cada conta/período
    df["VERSAO_N"] = pd.to_numeric(df["VERSAO"], errors="coerce").fillna(1)
    df = (df.sort_values("VERSAO_N")
            .drop_duplicates(subset=["CNPJ_CIA", "DT_REFER", "DT_INI_EXERC", "DT_FIM_EXERC", "CD_CONTA"],
                             keep="last"))
    return df


# ---------------------------------------------------------------------------
# Seleção de contas
# ---------------------------------------------------------------------------
def _conta(df, codigo=None, ds_contem=None, ds_exata=None):
    """Devolve dict {(cnpj, dt_ini, dt_fim): valor} da conta pedida."""
    if df.empty:
        return {}
    s = df
    if codigo:
        s = s[s["CD_CONTA"] == codigo]
    if ds_exata:
        s = s[s["DS_NORM"] == _norm(ds_exata)]
    if ds_contem:
        s = s[s["DS_NORM"].str.contains(_norm(ds_contem), na=False)]
    return {(r.CNPJ_CIA, r.DT_INI_EXERC, r.DT_FIM_EXERC): r.VL for r in s.itertuples()}


def _soma_contas(df, filtro):
    """Soma várias contas (ex.: depreciação em mais de uma linha do DFC)."""
    if df.empty:
        return {}
    s = df[filtro(df)]
    if s.empty:
        return {}
    g = s.groupby(["CNPJ_CIA", "DT_INI_EXERC", "DT_FIM_EXERC"])["VL"].sum()
    return {k: v for k, v in g.items()}


def extrair_fluxos(dre, dfc):
    """Contas de fluxo (DRE/DFC): dict nome -> {(cnpj, dt_ini, dt_fim): valor}."""
    lucro = _conta(dre, ds_contem="atribuido a socios da empresa controladora")
    if not lucro:
        lucro = _conta(dre, ds_contem="atribuido aos acionistas controladores")
    lucro_total = {}
    for padrao in ("lucro/prejuizo consolidado do periodo",
                   "lucro ou prejuizo liquido consolidado do periodo",
                   "lucro ou prejuizo liquido do periodo",
                   "lucro/prejuizo do periodo",
                   "lucro/prejuizo consolidado"):
        lucro_total.update({k: v for k, v in _conta(dre, ds_contem=padrao).items()
                            if k not in lucro_total})
    # Lucro atribuível aos controladores tem preferência, mas só quando é
    # diferente de zero: várias companhias entregam a linha 3.11.01 zerada
    # na CVM (ex.: Sabesp até o 1T26) e o zero não pode sobrescrever o
    # lucro consolidado (auditoria contra releases, 2026-12-29).
    lucro_final = dict(lucro_total)
    lucro_final.update({k: v for k, v in lucro.items() if v})
    # Se só existe o atribuível (sem consolidado), mantém mesmo zerado:
    # aí o zero pode ser o resultado legítimo do período.
    lucro_final.update({k: v for k, v in lucro.items() if k not in lucro_final})

    depreciacao = _soma_contas(dfc, lambda d: d["CD_CONTA"].str.startswith("6.01") &
                               d["DS_NORM"].str.contains("deprecia|amortiza|exaust|deplec", na=False) &
                               ~d["DS_NORM"].str.contains(
                                   "principal|juros|arrendamento|custo amortizado|"
                                   "valor justo|atualizacao", na=False))
    dividendos = _soma_contas(dfc, lambda d: d["CD_CONTA"].str.startswith("6.03") &
                              d["DS_NORM"].str.contains("dividendo|juros sobre", na=False) &
                              d["DS_NORM"].str.contains("pag", na=False) &
                              ~d["DS_NORM"].str.contains("nao controladores|recebid", na=False))
    dividendos = {k: abs(v) for k, v in dividendos.items()}

    return {
        "receita": _conta(dre, codigo="3.01"),
        "lucro_bruto": _conta(dre, codigo="3.03"),
        "ebit": _conta(dre, ds_exata="Resultado Antes do Resultado Financeiro e dos Tributos"),
        "lucro_liquido": lucro_final,
        "fco": _conta(dfc, codigo="6.01"),
        "depreciacao": depreciacao,
        "dividendos_pagos": dividendos,
    }


def extrair_estoques(bpa, bpp):
    """Contas de balanço: dict nome -> {(cnpj, dt_fim): valor}."""
    def por_data(d):
        return {(cnpj, fim): v for (cnpj, _ini, fim), v in d.items()}

    # Aplicações financeiras NÃO circulantes (1.02.01.01/.02/.03): nas
    # seguradoras é onde fica a maior parte das aplicações (ex.: BB
    # Seguridade tinha R$ 3,48 bi ao custo amortizado fora do circulante).
    # Só as três contas de segundo nível, para não somar subcontas em dobro.
    aplicacoes_nc = _soma_contas(
        bpa, lambda d: d["CD_CONTA"].isin(["1.02.01.01", "1.02.01.02", "1.02.01.03"]) &
        d["DS_NORM"].str.contains("aplicacoes financeiras", na=False))

    return {
        "caixa": por_data(_conta(bpa, codigo="1.01.01")),
        "aplicacoes_financeiras": por_data(_conta(bpa, codigo="1.01.02")),
        "aplicacoes_nc": por_data(aplicacoes_nc),
        "divida_cp": por_data(_conta(bpp, codigo="2.01.04")),
        "divida_lp": por_data(_conta(bpp, codigo="2.02.01")),
        # Consolidado; nas demonstrações individuais o rótulo é só "Patrimônio Líquido"
        "patrimonio_liquido": por_data({**_conta(bpp, ds_exata="Patrimônio Líquido"),
                                        **_conta(bpp, ds_exata="Patrimônio Líquido Consolidado")}),
        # Para derivar o PL dos controladores (PL total − não controladores)
        "patrimonio_nao_controladores": por_data(
            _conta(bpp, codigo="2.03.09",
                   ds_exata="Participação dos Acionistas Não Controladores")),
    }


# ---------------------------------------------------------------------------
# Montagem dos trimestres isolados
# ---------------------------------------------------------------------------
FIM_TRIMESTRE = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
INI_TRIMESTRE = {1: "01-01", 2: "04-01", 3: "07-01", 4: "10-01"}


def valor_trimestre(fluxo, cnpj, ano, tri):
    """Valor isolado do trimestre a partir das linhas da CVM.

    Ordem: linha já isolada da ITR -> acumulado menos acumulado anterior ->
    (4T) DFP anual menos acumulado de 9 meses.
    """
    ini = f"{ano}-{INI_TRIMESTRE[tri]}"
    fim = f"{ano}-{FIM_TRIMESTRE[tri]}"
    if (cnpj, ini, fim) in fluxo:
        return fluxo[(cnpj, ini, fim)]
    # Acumulado do exercício (começa em janeiro na maioria; em abril nas
    # empresas com ano fiscal deslocado, ex.: São Martinho) menos o
    # acumulado até o trimestre anterior, com o mesmo início de exercício.
    fim_ant = f"{ano}-{FIM_TRIMESTRE[tri - 1]}" if tri > 1 else f"{ano - 1}-12-31"
    for ini_acum, acumulado in _acumulados(fluxo).get((cnpj, fim), []):
        if ini_acum < ini:
            acumulado_ant = fluxo.get((cnpj, ini_acum, fim_ant))
            if acumulado_ant is not None:
                # Acumulado zerado é placeholder de demonstração não
                # preenchida (ex.: TIM na DFP 2025), não resultado real:
                # derivar dele geraria um trimestre absurdo.
                if acumulado == 0 and acumulado_ant != 0:
                    return None
                return acumulado - acumulado_ant
    return None


_INDICE_ACUMULADO = {}


def _acumulados(fluxo):
    """Índice {(cnpj, dt_fim): [(dt_ini, valor)]} para não varrer o dict todo."""
    chave = id(fluxo)
    if chave not in _INDICE_ACUMULADO:
        indice = {}
        for (cnpj, ini, fim), valor in fluxo.items():
            indice.setdefault((cnpj, fim), []).append((ini, valor))
        _INDICE_ACUMULADO[chave] = indice
    return _INDICE_ACUMULADO[chave]


def montar_linhas(fluxos, estoques, ano_atual):
    linhas = []
    cnpj_para_tickers = {}
    for ticker, info in MAPA_TICKER_CVM.items():
        cnpj_para_tickers.setdefault(info["cnpj"], []).append(ticker)

    for ano in range(ano_atual - ANOS_HISTORICO, ano_atual + 1):
        for tri in (1, 2, 3, 4):
            fim = f"{ano}-{FIM_TRIMESTRE[tri]}"
            for cnpj, tickers in cnpj_para_tickers.items():
                valores = {nome: valor_trimestre(fluxo, cnpj, ano, tri)
                           for nome, fluxo in fluxos.items()}
                if not valores["receita"] and not valores["lucro_liquido"]:
                    continue  # sem divulgação no período (ou demonstração zerada)
                est = {nome: mapa.get((cnpj, fim)) for nome, mapa in estoques.items()}
                for ticker in tickers:
                    info = MAPA_TICKER_CVM[ticker]
                    linhas.append({
                        "ticker": ticker, "empresa": info["nome"], "cnpj": cnpj,
                        "cd_cvm": info["cd_cvm"], "tipo": info["tipo"],
                        "periodo": f"{ano}T{tri}", "ano": ano, "trimestre": tri,
                        "data_fim": fim, **valores, **est,
                    })
    return pd.DataFrame(linhas)


# ---------------------------------------------------------------------------
# Indicadores derivados
# ---------------------------------------------------------------------------
def _pct(num, den):
    return (num / den * 100) if pd.notna(num) and pd.notna(den) and den not in (0, None) else None


def calcular_indicadores(df):
    df = df.sort_values(["ticker", "ano", "trimestre"]).reset_index(drop=True)
    # Depreciação negativa é captura errada de outra linha do DFC, não D&A:
    # anula para nunca gerar EBITDA menor que o EBIT por esse motivo.
    df.loc[df["depreciacao"] < 0, "depreciacao"] = None
    # EBITDA = EBIT + depreciação/amortização do DFC (só onde há EBIT; banco não tem)
    df["ebitda"] = df.apply(
        lambda r: r["ebit"] + r["depreciacao"]
        if pd.notna(r["ebit"]) and pd.notna(r["depreciacao"]) else None, axis=1)
    # Receita zerada em holding de seguros não é receita: vira vazio
    df.loc[df["receita"] == 0, "receita"] = None
    # Banco e seguradora têm plano de contas financeiro: EBITDA, lucro bruto
    # e "dívida" das contas genéricas não têm o significado operacional
    # (na BB Seguridade, 2.02.01 é o passivo não circulante total).
    df.loc[df["tipo"].isin(["banco", "seguradora"]),
           ["lucro_bruto", "ebit", "ebitda", "divida_cp", "divida_lp"]] = None

    # Caixa total: circulante para empresas operacionais; nas seguradoras
    # inclui também as aplicações financeiras não circulantes, que é onde
    # elas concentram as aplicações (auditoria BBSE3: −43% sem isso).
    df["caixa_total"] = df[["caixa", "aplicacoes_financeiras"]].sum(axis=1, min_count=1)
    seg = df["tipo"] == "seguradora"
    df.loc[seg, "caixa_total"] = (
        df.loc[seg, ["caixa", "aplicacoes_financeiras", "aplicacoes_nc"]]
        .sum(axis=1, min_count=1))

    # PL dos controladores = PL total − participação de não controladores
    # (conta 2.03.09); sem a conta, o PL total já é o dos controladores.
    df["patrimonio_controladores"] = (
        df["patrimonio_liquido"] - df["patrimonio_nao_controladores"].fillna(0))
    df["divida_bruta"] = df[["divida_cp", "divida_lp"]].sum(axis=1, min_count=1)
    df["divida_liquida"] = df["divida_bruta"] - df["caixa_total"]

    df["margem_bruta_pct"] = [_pct(a, b) for a, b in zip(df["lucro_bruto"], df["receita"])]
    df["margem_ebitda_pct"] = [_pct(a, b) for a, b in zip(df["ebitda"], df["receita"])]
    df["margem_liquida_pct"] = [_pct(a, b) for a, b in zip(df["lucro_liquido"], df["receita"])]

    # Acumulado de 12 meses (soma dos últimos 4 trimestres) por ticker,
    # só quando os 4 trimestres são consecutivos (sem buraco na série)
    df["_idx_periodo"] = df["ano"] * 4 + df["trimestre"]
    for col in ("ebitda", "lucro_liquido", "receita"):
        def _soma_12m(grupo, col=col):
            soma = grupo[col].rolling(4, min_periods=4).sum()
            consecutivo = (grupo["_idx_periodo"].rolling(4).max()
                           - grupo["_idx_periodo"].rolling(4).min() == 3)
            return soma.where(consecutivo)
        df[f"{col}_12m"] = df.groupby("ticker", group_keys=False).apply(_soma_12m)
    df["divida_liquida_ebitda"] = [
        (d / e) if pd.notna(d) and pd.notna(e) and e > 0 else None
        for d, e in zip(df["divida_liquida"], df["ebitda_12m"])]
    # ROE sobre o PL dos controladores (o lucro é o atribuível a eles);
    # continua sendo PL final do período, não PL médio — ver README.
    df["roe_12m_pct"] = [_pct(l, pl) for l, pl in zip(df["lucro_liquido_12m"],
                                                       df["patrimonio_controladores"])]

    # Variações ano contra ano (mesmo trimestre do ano anterior, casado por
    # ano/trimestre — não por posição, para não comparar errado se houver
    # buraco na série)
    anterior = df[["ticker", "ano", "trimestre", "receita", "ebitda", "lucro_liquido"]].copy()
    anterior["ano"] = anterior["ano"] + 1
    anterior = anterior.rename(columns={c: f"{c}_ano_anterior"
                                        for c in ("receita", "ebitda", "lucro_liquido")})
    df = df.merge(anterior, on=["ticker", "ano", "trimestre"], how="left")
    for col in ("receita", "ebitda", "lucro_liquido"):
        df[f"{col}_yoy_pct"] = [
            ((a - b) / abs(b) * 100) if pd.notna(a) and pd.notna(b) and b != 0 else None
            for a, b in zip(df[col], df[f"{col}_ano_anterior"])]
    return df.drop(columns=["_idx_periodo", "receita_ano_anterior",
                            "ebitda_ano_anterior", "lucro_liquido_ano_anterior"])


COLUNAS_SAIDA = [
    "ticker", "empresa", "cnpj", "cd_cvm", "tipo", "periodo", "ano", "trimestre",
    "data_fim", "receita", "lucro_bruto", "ebit", "depreciacao", "ebitda",
    "lucro_liquido", "margem_bruta_pct", "margem_ebitda_pct", "margem_liquida_pct",
    "caixa", "aplicacoes_financeiras", "aplicacoes_nc", "caixa_total",
    "divida_cp", "divida_lp",
    "divida_bruta", "divida_liquida", "patrimonio_liquido",
    "patrimonio_controladores", "fco",
    "dividendos_pagos", "receita_12m", "ebitda_12m", "lucro_liquido_12m",
    "divida_liquida_ebitda", "roe_12m_pct",
    "receita_yoy_pct", "ebitda_yoy_pct", "lucro_liquido_yoy_pct",
]


def main():
    ano_atual = date.today().year
    tickers_alvo = [t.replace(".SA", "") for t in ibrx_selecao] or list(MAPA_TICKER_CVM)
    sem_mapa = [t for t in tickers_alvo if t not in MAPA_TICKER_CVM]
    if sem_mapa:
        log(f"Tickers sem mapeamento CVM (ignorados): {', '.join(sem_mapa)}", erro=True)
    cnpjs = {MAPA_TICKER_CVM[t]["cnpj"] for t in tickers_alvo if t in MAPA_TICKER_CVM}
    log(f"{len(tickers_alvo) - len(sem_mapa)} tickers mapeados, {len(cnpjs)} companhias")

    dre_todos, dfc_todos, bpa_todos, bpp_todos = [], [], [], []
    # ITR: ano atual e 2 anteriores | DFP: 3 anos anteriores (fecha o 4T)
    planos = [("ITR", ano) for ano in range(ano_atual - 2, ano_atual + 1)] + \
             [("DFP", ano) for ano in range(ano_atual - 3, ano_atual)]
    for tipo, ano in planos:
        zf = baixar_zip(tipo, ano)
        if zf is None:
            continue
        dre_todos.append(ler_demonstracao(zf, tipo, "DRE", ano, cnpjs))
        dfc_todos.append(ler_demonstracao(zf, tipo, "DFC_MI", ano, cnpjs))
        bpa_todos.append(ler_demonstracao(zf, tipo, "BPA", ano, cnpjs))
        bpp_todos.append(ler_demonstracao(zf, tipo, "BPP", ano, cnpjs))

    def juntar(partes):
        partes = [p for p in partes if not p.empty]
        return pd.concat(partes, ignore_index=True) if partes else pd.DataFrame()

    fluxos = extrair_fluxos(juntar(dre_todos), juntar(dfc_todos))
    estoques = extrair_estoques(juntar(bpa_todos), juntar(bpp_todos))
    df = montar_linhas(fluxos, estoques, ano_atual)
    if df.empty:
        log("Nenhum dado gerado. Verifique a conexão com a CVM.", erro=True)
        sys.exit(1)

    df = calcular_indicadores(df)
    # Descarta períodos antigos soltos (ex.: ano fiscal deslocado) e mantém
    # só os últimos 12 trimestres por ticker (3 anos de tela)
    df = df[(df["ano"] > ano_atual - 3) |
            ((df["ano"] == ano_atual - 3) & (df["trimestre"] == 4))]
    df = df.groupby("ticker", group_keys=False).tail(12)
    df = df[[c for c in COLUNAS_SAIDA if c in df.columns]]
    df.to_csv(ARQUIVO_SAIDA, index=False, encoding="utf-8")

    log(f"bunker_fundamentos.csv gravado: {len(df)} linhas, "
        f"{df['ticker'].nunique()} tickers, período mais recente {df['periodo'].max()}")
    faltando = [t for t in tickers_alvo if t in MAPA_TICKER_CVM and t not in set(df["ticker"])]
    if faltando:
        log(f"Mapeados mas sem dados no período: {', '.join(faltando)}", erro=True)


if __name__ == "__main__":
    main()
