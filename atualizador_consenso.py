# -*- coding: utf-8 -*-
"""
atualizador_consenso.py — Robô de consenso do Bunker (Radar Caçadores de Elite).

Coleta no Yahoo Finance (via yfinance), para cada ticker do ibrx_selecao:
  - histórico: EPS real vs. EPS esperado pelos analistas nos últimos
    trimestres divulgados (earnings_history), com a surpresa em %;
  - próximo trimestre a divulgar (período "0q"): EPS e receita esperados,
    faixa mínima/máxima e número de analistas.

Grava bunker_consenso.csv na mesma pasta. A página do Radar só lê esse CSV
com cache compartilhado — nenhum aluno chama o Yahoo.

Robustez (o Yahoo é instável e não oficial):
  - pausa entre tickers e retentativa com backoff em erro/timeout;
  - merge com o CSV anterior: ticker que falhar nesta rodada mantém as
    linhas antigas (com a data_coleta antiga) em vez de sumir;
  - ticker sem cobertura de analistas simplesmente não gera linhas e é
    contado no log.

Uso: python atualizador_consenso.py   (na raiz do repo do Bunker)
Dependências: pandas, yfinance.
"""

import os
import sys
import time
from datetime import date, datetime, timezone, timedelta

import pandas as pd

# config_ativos.py fica na raiz do Bunker, ao lado deste robô. O caminho
# extra permite rodar localmente a partir da pasta do pacote.
_AQUI = os.path.dirname(os.path.abspath(__file__))
for _p in (_AQUI, os.path.join(_AQUI, "..", "bunker-dados-mercado"), os.getcwd()):
    if os.path.isfile(os.path.join(_p, "config_ativos.py")) and _p not in sys.path:
        sys.path.insert(0, _p)

from config_ativos import ibrx_selecao  # noqa: E402

import yfinance as yf  # noqa: E402

SAIDA = os.path.join(_AQUI, "bunker_consenso.csv")
FONTE = "Yahoo Finance (yfinance)"
PAUSA_ENTRE_TICKERS = 1.0     # segundos; educado com o Yahoo
TENTATIVAS = 3
BACKOFF = (5, 15)             # espera antes da 2ª e da 3ª tentativa

COLUNAS = [
    "ticker", "periodo", "tipo", "eps_real", "eps_esperado",
    "eps_esperado_min", "eps_esperado_max", "surpresa_pct",
    "receita_esperada", "receita_esperada_min", "receita_esperada_max",
    "moeda_eps", "moeda_receita", "analistas_eps", "analistas_receita",
    "data_coleta", "fonte",
]


def log(msg):
    print(f"[{datetime.now().strftime('%d/%m/%Y %H:%M:%S')}] {msg}", flush=True)


def rotulo_periodo(data):
    """date/datetime -> '2026T3'."""
    return f"{data.year}T{(data.month - 1) // 3 + 1}"


def proximo_trimestre(data):
    """Primeiro dia do trimestre seguinte ao da data."""
    ano, tri = data.year, (data.month - 1) // 3
    tri += 1
    if tri == 4:
        ano, tri = ano + 1, 0
    return date(ano, tri * 3 + 1, 1)


def _num(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(v) else v


def _linha(ticker, periodo, tipo, hoje, **kw):
    linha = {c: None for c in COLUNAS}
    linha.update(ticker=ticker, periodo=periodo, tipo=tipo,
                 data_coleta=hoje, fonte=FONTE)
    linha.update(kw)
    return linha


def coletar_ticker(ticker, hoje):
    """Linhas de consenso de um ticker. Levanta exceção se o Yahoo falhar
    de vez (o chamador decide retentar/manter o dado antigo)."""
    tk = yf.Ticker(f"{ticker}.SA")
    historico = tk.earnings_history
    est_eps = tk.earnings_estimate
    est_receita = tk.revenue_estimate

    linhas = []
    moeda_eps = moeda_receita = None
    if est_eps is not None and len(est_eps) and "currency" in est_eps.columns:
        moeda_eps = est_eps["currency"].dropna().iloc[0] if est_eps["currency"].notna().any() else None
    if est_receita is not None and len(est_receita) and "currency" in est_receita.columns:
        moeda_receita = (est_receita["currency"].dropna().iloc[0]
                         if est_receita["currency"].notna().any() else None)

    ultimo_periodo = None
    if historico is not None and len(historico):
        for data_tri, row in historico.iterrows():
            eps_real = _num(row.get("epsActual"))
            eps_esp = _num(row.get("epsEstimate"))
            if eps_real is None and eps_esp is None:
                continue
            surpresa = _num(row.get("surprisePercent"))
            if surpresa is None and eps_real is not None and eps_esp:
                surpresa = (eps_real - eps_esp) / abs(eps_esp)
            data_tri = pd.Timestamp(data_tri).date()
            ultimo_periodo = max(ultimo_periodo or data_tri, data_tri)
            linhas.append(_linha(
                ticker, rotulo_periodo(data_tri), "historico", hoje,
                eps_real=eps_real, eps_esperado=eps_esp,
                surpresa_pct=None if surpresa is None else surpresa * 100,
                moeda_eps=moeda_eps,
            ))

    # Próximo trimestre a divulgar = período "0q" das estimativas.
    # O rótulo sai do último trimestre do histórico + 1; sem histórico,
    # usa o trimestre corrente do calendário.
    if ultimo_periodo is not None:
        rotulo_proximo = rotulo_periodo(proximo_trimestre(ultimo_periodo))
    else:
        rotulo_proximo = rotulo_periodo(date.today())

    proxima = {}
    if est_eps is not None and "0q" in est_eps.index:
        r = est_eps.loc["0q"]
        if _num(r.get("avg")) is not None:
            proxima.update(
                eps_esperado=_num(r.get("avg")),
                eps_esperado_min=_num(r.get("low")),
                eps_esperado_max=_num(r.get("high")),
                analistas_eps=_num(r.get("numberOfAnalysts")),
                moeda_eps=moeda_eps,
            )
    if est_receita is not None and "0q" in est_receita.index:
        r = est_receita.loc["0q"]
        # Receita esperada zero/negativa é dado quebrado da fonte, não estimativa
        if _num(r.get("avg")) is not None and _num(r.get("avg")) > 0:
            proxima.update(
                receita_esperada=_num(r.get("avg")),
                receita_esperada_min=_num(r.get("low")),
                receita_esperada_max=_num(r.get("high")),
                analistas_receita=_num(r.get("numberOfAnalysts")),
                moeda_receita=moeda_receita,
            )
    if proxima:
        linhas.append(_linha(ticker, rotulo_proximo, "proximo", hoje, **proxima))

    return linhas


def coletar_com_retentativa(ticker, hoje):
    ultimo_erro = None
    for tentativa in range(TENTATIVAS):
        try:
            return coletar_ticker(ticker, hoje)
        except Exception as exc:  # timeout, bloqueio, formato inesperado...
            ultimo_erro = exc
            if tentativa < TENTATIVAS - 1:
                espera = BACKOFF[min(tentativa, len(BACKOFF) - 1)]
                log(f"  {ticker}: tentativa {tentativa + 1} falhou "
                    f"({type(exc).__name__}); aguardando {espera}s")
                time.sleep(espera)
    raise ultimo_erro


def main():
    inicio = time.time()
    hoje = datetime.now(timezone(timedelta(hours=-3))).date().isoformat()
    tickers = sorted(set(a.replace(".SA", "") for a in ibrx_selecao))
    log(f"=== CONSENSO DO BUNKER: {len(tickers)} tickers ===")

    # CSV anterior: base do merge (ticker que falhar mantém o dado antigo)
    anterior = pd.DataFrame(columns=COLUNAS)
    if os.path.isfile(SAIDA):
        try:
            anterior = pd.read_csv(SAIDA, dtype={"ticker": str, "periodo": str})
            log(f"CSV anterior: {len(anterior)} linhas, "
                f"{anterior['ticker'].nunique()} tickers")
        except Exception as exc:
            log(f"Aviso: não consegui ler o CSV anterior ({exc}); seguindo sem merge")

    novas, falhas, sem_cobertura = [], [], []
    for i, ticker in enumerate(tickers, 1):
        try:
            linhas = coletar_com_retentativa(ticker, hoje)
        except Exception as exc:
            falhas.append(ticker)
            log(f"[{i}/{len(tickers)}] {ticker}: FALHOU ({type(exc).__name__}: "
                f"{str(exc)[:100]}) — mantendo dado anterior, se houver")
            linhas = []
        if linhas:
            novas.extend(linhas)
        elif ticker not in falhas:
            sem_cobertura.append(ticker)
        if i < len(tickers):
            time.sleep(PAUSA_ENTRE_TICKERS)

    df_novo = pd.DataFrame(novas, columns=COLUNAS)
    # Merge por (ticker, tipo): se a rodada nova não trouxe histórico ou
    # estimativa de um ticker que tinha dado anterior, reaproveita as
    # linhas antigas daquele tipo (o Yahoo oscila entre rodadas).
    reaproveitados = pd.DataFrame(columns=COLUNAS)
    if len(anterior):
        chaves_novas = set(zip(df_novo["ticker"], df_novo["tipo"])) if len(df_novo) else set()
        mascara = [chave not in chaves_novas
                   for chave in zip(anterior["ticker"], anterior["tipo"])]
        reaproveitados = anterior[mascara]
        if len(reaproveitados):
            log(f"Reaproveitando dado anterior de "
                f"{reaproveitados['ticker'].nunique()} tickers: "
                f"{sorted(reaproveitados['ticker'].unique())}")
    df = pd.concat([df_novo, reaproveitados], ignore_index=True)
    if len(df):
        df = (df.drop_duplicates(subset=["ticker", "periodo", "tipo"], keep="first")
                .sort_values(["ticker", "periodo", "tipo"])
                .reset_index(drop=True))
    df.to_csv(SAIDA, index=False)

    com_historico = df[df["tipo"] == "historico"]["ticker"].nunique() if len(df) else 0
    com_estimativa = df[df["tipo"] == "proximo"]["ticker"].nunique() if len(df) else 0
    log(f"=== FIM em {(time.time() - inicio) / 60:.1f} min: {len(df)} linhas gravadas ===")
    log(f"Cobertura: {com_historico}/{len(tickers)} tickers com histórico de surpresa, "
        f"{com_estimativa}/{len(tickers)} com estimativa do próximo trimestre, "
        f"{len(sem_cobertura)} sem cobertura de analistas, {len(falhas)} falhas nesta rodada")
    if sem_cobertura:
        log(f"Sem cobertura: {sem_cobertura}")
    if falhas:
        log(f"Falhas (dado anterior mantido quando existia): {falhas}")


if __name__ == "__main__":
    main()
