"""
Bot Monitor de Promoções — Telegram (Telethon) -> WhatsApp (CallMeBot)
======================================================================
Escuta os grupos e canais de promoção em que a SUA conta do Telegram
está (sem precisar ser admin nem adicionar bot), lê texto e legendas
de fotos/vídeos, filtra por palavras-chave ou produtos com preço, e
envia alerta no seu WhatsApp via CallMeBot (e opcionalmente nas suas
Mensagens Salvas do Telegram).

Comandos úteis:
  python bot.py                          -> inicia o monitoramento
  python bot.py --testar-whatsapp        -> testa envio no WhatsApp (CallMeBot)
  python bot.py --testar-filtro "texto"  -> testa suas regras offline
  python bot.py --listar-grupos          -> lista os grupos/canais da sua conta

Coleta de preços para análise (grava em historico_precos, sem alertas):
  python bot.py --coletar --ultimas-horas 72
  python bot.py --coletar --desde 2026-11-01 --ate 2026-11-30
  python bot.py --coletar --desde 2026-10-01 --busca "ssd nvme 1tb"
  python bot.py --coletar --ultimas-horas 168 --canal @promoburnof --produto aoc
  python bot.py --resumo                 -> menor/maior/média/último por produto
  python bot.py --exportar precos.csv    -> exporta a série para o Excel
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import hashlib
import logging
import os
import re
import sqlite3
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
import html, json

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("bot-promocoes")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _carregar_dotenv() -> None:
    """Lê o arquivo .env na mesma pasta, se existir (sem dependência extra).

    Variáveis já definidas no ambiente têm prioridade sobre o .env.
    """
    caminho = os.path.join(BASE_DIR, ".env")
    try:
        with open(caminho, encoding="utf-8") as f:
            for linha in f:
                linha = linha.strip()
                if not linha or linha.startswith("#") or "=" not in linha:
                    continue
                chave, valor = linha.split("=", 1)
                valor = valor.strip().strip('"').strip("'")
                os.environ.setdefault(chave.strip(), valor)
    except FileNotFoundError:
        pass


_carregar_dotenv()

# ===========================================================================
# CONFIGURAÇÃO DAS SUAS REGRAS — é aqui que você personaliza!
# ===========================================================================

# 1) PALAVRAS_CHAVE (alerta direto — SEMPRE avisa quando der match):
#    Ideal para expressões genéricas de promoção, sem comparar histórico
#    de menor preço entre produtos diferentes.
#    - String: procura a frase (ignora acentos, maiúsculas e espaços extras).
#    - Lista de strings: todos os termos precisam aparecer em qualquer ordem.
PALAVRAS_CHAVE: list[str | list[str]] = [
    "menor valor postado",
    "bug",
    "baixou",
    "promoção relâmpago",
    "menor valor",
    "corre",
    # Exemplos extras:
    # "bug de preco",
    # ["cupom", "100%"],
]

# 2) PRODUTOS (acompanhamento de produto específico + menor preço / teto):
#    - "palavras_chave": todos os termos precisam aparecer na mensagem.
#      Dica: use os termos essenciais (ex.: ["redragon", "zeus", "pro"] pega
#      tanto "Fone Redragon Zeus Pro" quanto "Headset Redragon Zeus Pro").
#    - "teto_preco": opcional (None ou omitido = avisa só quando bater o
#      menor preço já visto; com valor, avisa também sempre que for <= teto).
PRODUTOS: list[dict[str, Any]] = [
    {
        "nome": "Monitor Portátil",
        "palavras_chave": ["Monitor portátil"],
        "teto_preco": None,
    },
    {
        "nome": "Fone Redragon",
        "palavras_chave": ["Redragon H510-PRO", "Fone Redragon", "Fone", "Redragon"],
        "teto_preco": None,
    },
    {
        "nome": "Shampoo Anticaspa/Dercos",
        "palavras_chave": ["Shampoo Anticaspa", "Dercos"],
        "teto_preco": None,
    },
    {
        "nome": "Air Fryer",
        "palavras_chave": ["Air Fryer", "fritadeira elétrica"],
        "teto_preco": None,
    },
    {
        "nome": "Cupom",
        "palavras_chave": ["Cupom"],
        "teto_preco": None,
    },
    {
        "nome": "Tenis nike air force",
        "palavras_chave": ["Tenis Nike", "air force"],
        "teto_preco": None,
    },
    {
        "nome": "Meia Lupo",
        "palavras_chave": ["Meia", "Lupo"],
        "teto_preco": None,
    },
    # Adicione outros produtos copiando o bloco acima:
    # {
    #     "nome": "SSD NVMe 1TB",
    #     "palavras_chave": ["ssd", "nvme", "1tb"],
    #     "teto_preco": 350.00,
    # },
]

# Se um item de PRODUTOS der match mas a mensagem não tiver preço "R$" no texto
# (ex.: preço só na imagem), avisar mesmo assim?
AVISAR_SEM_PRECO = True

# Opcional: restringir quais grupos/canais monitorar.
# Deixe vazio [] para monitorar TODOS os grupos e canais da sua conta.
# Aceita ID numérico, @username ou trecho do título (use --listar-grupos).
GRUPOS_MONITORADOS: list[str | int] = [
    -1001154335719,
    -1001587852524,
    -1001467478798,  
    -1001007742949,
]

# Opcional: grupos/canais que o bot deve ignorar (ex.: família, trabalho).
GRUPOS_IGNORADOS: list[str | int] = []

# 3) BUSCA NO HISTÓRICO AO INICIAR (recupera ofertas enquanto o bot estava offline):
#    Salva no precos.db a última mensagem vista em cada canal e, ao ligar de novo,
#    varre só o que chegou nesse intervalo — limitado ao teto de horas abaixo.
BUSCAR_HISTORICO_AO_INICIAR = True
BUSCAR_HISTORICO_HORAS = 24            # máximo de horas atrás para varrer
HISTORICO_MAX_MENSAGENS_POR_CANAL = 200
HISTORICO_PAUSA_ENVIO_SEGUNDOS = 3.0   # pausa (rate limit) entre envios no WhatsApp
HISTORICO_MAX_ALERTAS = 8              # acima disso, envia os mais recentes + 1 resumo

# ===========================================================================
# Credenciais e notificações (lidas do arquivo .env)
# ===========================================================================
TELEGRAM_API_ID = os.environ.get("TELEGRAM_API_ID", "").strip()
TELEGRAM_API_HASH = os.environ.get("TELEGRAM_API_HASH", "").strip()
TELEGRAM_SESSION = os.environ.get("TELEGRAM_SESSION", "sessao_telegram").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_BOT_CHAT_ID = os.environ.get("TELEGRAM_BOT_CHAT_ID", "").strip()
NTFY_TOPICO = os.environ.get("NTFY_TOPICO", "").strip()

# NOTIFY_WHATSAPP: callmebot | twilio | none
NOTIFY_WHATSAPP = os.environ.get("NOTIFY_WHATSAPP", "callmebot").strip().lower()
MEU_WHATSAPP = os.environ.get("MEU_WHATSAPP", "").strip()  # ex.: +5511999999999
CALLMEBOT_APIKEY = os.environ.get("CALLMEBOT_APIKEY", "").strip()

# Twilio (opcional, caso um dia troque do CallMeBot):
TWILIO_SID = os.environ.get("TWILIO_SID", "").strip()
TWILIO_TOKEN = os.environ.get("TWILIO_TOKEN", "").strip()
TWILIO_FROM = os.environ.get("TWILIO_FROM", "").strip()

# Enviar cópia do alerta também nas suas "Mensagens Salvas" do Telegram?
NOTIFY_TELEGRAM_SAVED = (
    os.environ.get("NOTIFY_TELEGRAM_SAVED", "true").strip().lower()
    in {"1", "true", "sim", "yes", "on"}
)

DB_PATH = os.path.join(BASE_DIR, "precos.db")

# ===========================================================================
# Normalização, extração de preço e links
# ===========================================================================
# Remove trechos de parcelamento/cupom/frete antes de buscar o preço à vista
PARCELA_OU_DESCONTO_RE = re.compile(
    r"(?:"
    r"(?:em\s+at[eé]\s+)?\d+\s*x\s*(?:de\s*)?r\$\s*[\d.,]+"
    r"|(?:cupom|desconto|cashback|economi[az]\w*|off|acima|frete|entrega)\s*(?:de\s*|por\s*)?(?::\s*)?r\$\s*[\d.,]+"
    r"|r\$\s*[\d.,]+\s*(?:de\s*desconto|off|de\s*cashback|de\s*frete|de\s*volta)"
    r")",
    re.IGNORECASE,
)

PRECO_RE = re.compile(
    r"r\$\s*(\d{1,3}(?:\.\d{3})+(?:,\d{2})?|\d+,\d{2}|\d+\.\d{2}(?!\d)|\d+)",
    re.IGNORECASE,
)

LINK_RE = re.compile(r"https?://[^\s<>()\"']+")


def normalizar(texto: str) -> str:
    """Minúsculo, sem acento e com espaços normalizados."""
    texto = unicodedata.normalize("NFKD", texto.lower())
    sem_acento = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", sem_acento).strip()


def formatar_reais(valor: float) -> str:
    """Formata float como moeda brasileira: 1299.9 -> 'R$ 1.299,90'."""
    bruto = f"{valor:,.2f}"
    return "R$ " + bruto.replace(",", "X").replace(".", ",").replace("X", ".")


def extrair_preco(texto: str) -> float | None:
    """Extrai o menor preço à vista em R$ no texto, ignorando parcelas e cupons."""
    limpo = PARCELA_OU_DESCONTO_RE.sub(" ", texto)
    precos: list[float] = []
    for m in PRECO_RE.finditer(limpo):
        bruto = m.group(1)
        if "," in bruto:
            valor_str = bruto.replace(".", "").replace(",", ".")
        elif re.fullmatch(r"\d+\.\d{2}", bruto):
            valor_str = bruto
        else:
            valor_str = bruto.replace(".", "")
        try:
            valor = float(valor_str)
            if valor > 0:
                precos.append(valor)
        except ValueError:
            continue
    return min(precos) if precos else None


def extrair_links_texto(texto: str) -> list[str]:
    """Extrai URLs presentes diretamente no texto."""
    links: list[str] = []
    for m in LINK_RE.finditer(texto):
        url = m.group(0).rstrip(".,;:!?)]}")
        if url and url not in links:
            links.append(url)
    return links


def extrair_links_mensagem(msg: Any, texto: str) -> list[str]:
    """Extrai links do texto, de hiperlinks ocultos e de botões inline."""
    links = extrair_links_texto(texto)

    # Hiperlinks formatados no Telegram (ex.: [Compre aqui](https://...))
    for ent in getattr(msg, "entities", None) or []:
        url = getattr(ent, "url", None)
        if url and url not in links:
            links.append(url)

    # Botões clicáveis abaixo da postagem (muito comum em canais de promo)
    markup = getattr(msg, "reply_markup", None)
    for row in getattr(markup, "rows", None) or []:
        for btn in getattr(row, "buttons", None) or []:
            url = getattr(btn, "url", None)
            if url and url not in links:
                links.append(url)

    return links


def escolher_link_principal(links: list[str]) -> str | None:
    """Prefere um link externo de loja em vez de link interno do Telegram."""
    for url in links:
        lower = url.lower()
        if "t.me/" not in lower and "telegram.me/" not in lower:
            return url
    return links[0] if links else None


@lru_cache(maxsize=None)
def _regex_termo(termo: str) -> re.Pattern[str] | None:
    """'corre' = palavra inteira | 'bug*' = prefixo (bug, bugou...) | '21' = número isolado."""
    prefixo = termo.endswith("*")
    termo = normalizar(termo.rstrip("*"))
    if not termo:
        return None
    if termo.isdigit():  # "21" pega "21pol", "21,5", 21" — mas não 210 nem 2021
        return re.compile(rf"(?<!\d){re.escape(termo)}(?!\d)")
    fim = "" if prefixo else r"(?!\w)"
    return re.compile(rf"(?<!\w){re.escape(termo)}{fim}")


def bateu_palavra_chave(norm: str, regra: str | list[str]) -> bool:
    termos = [regra] if isinstance(regra, str) else regra
    padroes = [p for p in (_regex_termo(t) for t in termos) if p]
    return bool(padroes) and all(p.search(norm) for p in padroes)


def rotulo_regra(regra: str | list[str]) -> str:
    return regra if isinstance(regra, str) else " + ".join(regra)


# ===========================================================================
# Banco SQLite — histórico de menores preços e deduplicação
# ===========================================================================
def init_db(path: str = DB_PATH) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE IF NOT EXISTS precos "
        "(produto TEXT PRIMARY KEY, menor_preco REAL, quando TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS avisados "
        "(chave TEXT PRIMARY KEY, quando TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS estado_canais "
        "(chat_id INTEGER PRIMARY KEY, ultimo_msg_id INTEGER NOT NULL, ultima_data TEXT NOT NULL)"
    )
    # Série histórica de preços (uma linha por produto por mensagem) — para análise
    db.execute(
        "CREATE TABLE IF NOT EXISTS historico_precos ("
        " produto TEXT NOT NULL, preco REAL NOT NULL, data_msg TEXT NOT NULL,"
        " chat_id INTEGER NOT NULL, canal TEXT, msg_id INTEGER NOT NULL,"
        " link TEXT, trecho TEXT,"
        " PRIMARY KEY (chat_id, msg_id, produto))"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_hist_produto_data "
        "ON historico_precos (produto, data_msg)"
    )
    # Compatibilidade caso exista tabela antiga criada com coluna "link"
    cols = {
        row[1] for row in db.execute("PRAGMA table_info(avisados)").fetchall()
    }
    if "chave" not in cols and "link" in cols:
        db.execute("ALTER TABLE avisados RENAME COLUMN link TO chave")
    db.commit()
    return db


def menor_preco_ate_agora(db: sqlite3.Connection, produto: str) -> float | None:
    row = db.execute(
        "SELECT menor_preco FROM precos WHERE produto = ?", (produto,)
    ).fetchone()
    return float(row[0]) if row else None


def registrar_preco(db: sqlite3.Connection, produto: str, preco: float) -> None:
    db.execute(
        "INSERT INTO precos (produto, menor_preco, quando) "
        "VALUES (?, ?, datetime('now')) "
        "ON CONFLICT(produto) DO UPDATE SET "
        "menor_preco = MIN(menor_preco, excluded.menor_preco), "
        "quando = datetime('now')",
        (produto, preco),
    )
    db.commit()


def gerar_chave_dedup(
    link: str | None, norm_texto: str, preco: float | None = None
) -> str:
    if link:
        sufixo = f"|p:{preco:.2f}" if preco is not None else ""
        return f"url:{link}{sufixo}"
    digest = hashlib.sha256(norm_texto[:240].encode("utf-8")).hexdigest()[:24]
    return f"txt:{digest}"


def ja_avisei(db: sqlite3.Connection, chave: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM avisados WHERE chave = ?", (chave,)
    ).fetchone()
    return row is not None


def marcar_avisado(db: sqlite3.Connection, chave: str) -> None:
    db.execute(
        "INSERT OR IGNORE INTO avisados (chave, quando) "
        "VALUES (?, datetime('now'))",
        (chave,),
    )
    db.commit()


def _normalizar_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def obter_estado_canal(
    db: sqlite3.Connection, chat_id: int
) -> tuple[int, datetime] | None:
    row = db.execute(
        "SELECT ultimo_msg_id, ultima_data FROM estado_canais WHERE chat_id = ?",
        (chat_id,),
    ).fetchone()
    if not row:
        return None
    try:
        data_utc = _normalizar_utc(datetime.fromisoformat(row[1]))
    except ValueError:
        return None
    return int(row[0]), data_utc


def atualizar_estado_canal(
    db: sqlite3.Connection, chat_id: int, msg_id: int, msg_date: datetime
) -> None:
    data_iso = _normalizar_utc(msg_date).isoformat()
    db.execute(
        "INSERT INTO estado_canais (chat_id, ultimo_msg_id, ultima_data) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET "
        "ultima_data = CASE "
        "  WHEN excluded.ultimo_msg_id >= estado_canais.ultimo_msg_id THEN excluded.ultima_data "
        "  ELSE estado_canais.ultima_data END, "
        "ultimo_msg_id = MAX(estado_canais.ultimo_msg_id, excluded.ultimo_msg_id)",
        (chat_id, int(msg_id), data_iso),
    )
    db.commit()


def calcular_corte_historico(
    ultima_data: datetime | None,
    agora: datetime | None = None,
    max_horas: float = BUSCAR_HISTORICO_HORAS,
) -> datetime:
    """Retorna a data mínima para varrer o histórico (nunca mais antiga que max_horas)."""
    agora_utc = _normalizar_utc(agora or datetime.now(timezone.utc))
    limite = agora_utc - timedelta(hours=max_horas)
    if ultima_data is not None:
        return max(_normalizar_utc(ultima_data), limite)
    return limite


# ===========================================================================
# Série histórica de preços (coleta para análise)
# ===========================================================================
def produtos_que_batem(
    norm: str, regras: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    regras = PRODUTOS if regras is None else regras
    return [p for p in regras if bateu_palavra_chave(norm, p.get("palavras_chave") or [])]


def coletar_de_mensagem(
    db: sqlite3.Connection,
    msg: Any,
    chat_id: int,
    canal: str,
    username: str | None,
    regras: list[dict[str, Any]] | None = None,
) -> int:
    """Grava em historico_precos o preço de cada produto que a mensagem cita.

    Não faz commit (quem chama decide) e devolve quantas linhas NOVAS entraram.
    Repetir a mesma mensagem não duplica: a chave é (canal, mensagem, produto).
    """
    texto = getattr(msg, "raw_text", None) or ""
    if not texto.strip() or not getattr(msg, "date", None):
        return 0
    preco = extrair_preco(texto)
    if preco is None:
        return 0
    norm = normalizar(texto)
    link = escolher_link_principal(extrair_links_mensagem(msg, texto))
    if not link and username:
        link = f"https://t.me/{username}/{msg.id}"
    data_iso = _normalizar_utc(msg.date).isoformat()

    novos = 0
    for produto in produtos_que_batem(norm, regras):
        nome = produto.get("nome") or " + ".join(produto["palavras_chave"])
        cur = db.execute(
            "INSERT OR IGNORE INTO historico_precos "
            "(produto, preco, data_msg, chat_id, canal, msg_id, link, trecho) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (nome, preco, data_iso, int(chat_id), canal, int(msg.id), link, texto.strip()[:300]),
        )
        novos += cur.rowcount
    return novos


def _parse_data(texto: str, fim_do_dia: bool = False) -> datetime:
    """Aceita 2026-12-01, 01/12/2026 ou 01/12/2026 14:30 (horário local)."""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(texto.strip(), fmt)
        except ValueError:
            continue
        if fim_do_dia and "%H" not in fmt:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.astimezone(timezone.utc)  # data "ingênua" = horário local
    raise SystemExit(f"Data inválida: {texto!r} (use AAAA-MM-DD ou DD/MM/AAAA)")


def _regras_da_cli(args: argparse.Namespace) -> tuple[list[dict[str, Any]], str | None]:
    """Define quais produtos procurar e um termo para a busca do próprio Telegram."""
    if args.busca:
        termos = args.busca.split()
        # O Telegram filtra no servidor pelo termo mais longo; o resto é conferido aqui
        termo_servidor = max((t.rstrip("*") for t in termos), key=len)
        return [{"nome": args.busca, "palavras_chave": termos}], termo_servidor
    if args.produto:
        alvo = normalizar(args.produto)
        regras = [p for p in PRODUTOS if alvo in normalizar(p.get("nome") or "")]
        if not regras:
            raise SystemExit(
                f"Nenhum produto de PRODUTOS tem {args.produto!r} no nome. "
                f"Disponíveis: {[p.get('nome') for p in PRODUTOS]}"
            )
        return regras, None
    return PRODUTOS, None


async def coletar_historico(args: argparse.Namespace) -> None:
    """Varre o histórico dos canais e grava os preços em historico_precos (sem alertas)."""
    agora = datetime.now(timezone.utc)
    ate = _parse_data(args.ate, fim_do_dia=True) if args.ate else agora
    if args.desde:
        desde = _parse_data(args.desde)
    else:
        desde = ate - timedelta(hours=args.ultimas_horas or 24)
    if desde >= ate:
        raise SystemExit("--desde precisa ser anterior a --ate.")

    regras, termo_servidor = _regras_da_cli(args)
    log.info(
        "Coletando de %s até %s | produtos: %s%s",
        desde.astimezone().strftime("%d/%m/%Y %H:%M"),
        ate.astimezone().strftime("%d/%m/%Y %H:%M"),
        [r.get("nome") for r in regras],
        f" | busca no Telegram: {termo_servidor!r}" if termo_servidor else "",
    )

    db = init_db()
    client = _criar_cliente_telegram()
    await client.start()
    total_lidas = total_novos = canais = 0
    try:
        async for dialog in client.iter_dialogs():
            if not (dialog.is_group or dialog.is_channel):
                continue
            username = getattr(dialog.entity, "username", None)
            titulo = dialog.name or username or f"chat_{dialog.id}"
            if args.canal:
                if not _corresponde_filtro_chat(args.canal, dialog.id, titulo, username):
                    continue
            elif not chat_permitido(dialog.id, titulo, username):
                continue

            canais += 1
            lidas = novos = 0
            async for msg in client.iter_messages(
                dialog.entity,
                limit=args.max_mensagens,
                offset_date=ate,          # começa em --ate e anda para trás
                search=termo_servidor,
            ):
                if not msg.date:
                    continue
                if _normalizar_utc(msg.date) < desde:
                    break
                lidas += 1
                novos += coletar_de_mensagem(db, msg, dialog.id, titulo, username, regras)
                if lidas % 500 == 0:
                    db.commit()
                    log.info("[%s] %d mensagens lidas...", titulo, lidas)
            db.commit()
            if lidas >= args.max_mensagens:
                log.warning(
                    "[%s] parou no limite de %d mensagens — use --max-mensagens maior "
                    "para ir mais longe", titulo, args.max_mensagens,
                )
            log.info("[%s] %d mensagens lidas, %d preços novos", titulo, lidas, novos)
            total_lidas += lidas
            total_novos += novos
    finally:
        await client.disconnect()
        db.close()

    log.info(
        "Coleta concluída: %d canais, %d mensagens lidas, %d preços novos gravados.",
        canais, total_lidas, total_novos,
    )


def _filtro_produto_sql(produto: str | None) -> tuple[str, tuple]:
    if not produto:
        return "", ()
    return " WHERE produto LIKE ?", (f"%{produto}%",)


def exportar_csv(caminho: str, produto: str | None = None) -> None:
    """Exporta a série histórica em CSV no padrão do Excel brasileiro (; e vírgula)."""
    db = init_db()
    onde, params = _filtro_produto_sql(produto)
    linhas = db.execute(
        "SELECT produto, preco, data_msg, canal, link, trecho FROM historico_precos"
        + onde + " ORDER BY produto, data_msg",
        params,
    ).fetchall()
    db.close()
    with open(caminho, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["produto", "preco", "data", "canal", "link", "trecho"])
        for prod, preco, data_iso, canal, link, trecho in linhas:
            data_local = datetime.fromisoformat(data_iso).astimezone()
            w.writerow([
                prod,
                f"{preco:.2f}".replace(".", ","),
                data_local.strftime("%d/%m/%Y %H:%M"),
                canal,
                link or "",
                (trecho or "").replace("\n", " "),
            ])
    print(f"✅ {len(linhas)} linhas exportadas para {caminho}")


def mostrar_resumo(produto: str | None = None) -> None:
    db = init_db()
    onde, params = _filtro_produto_sql(produto)
    linhas = db.execute(
        "SELECT produto, COUNT(*), MIN(preco), MAX(preco), AVG(preco), "
        "MIN(data_msg), MAX(data_msg), "
        "(SELECT preco FROM historico_precos h2 WHERE h2.produto = h.produto "
        " ORDER BY data_msg DESC LIMIT 1) "
        "FROM historico_precos h" + onde + " GROUP BY produto ORDER BY produto",
        params,
    ).fetchall()
    db.close()
    if not linhas:
        print("Nenhum preço no histórico ainda. Rode: python bot.py --coletar --ultimas-horas 72")
        return

    def d(iso: str) -> str:
        return datetime.fromisoformat(iso).astimezone().strftime("%d/%m/%Y")

    for prod, n, minimo, maximo, media, primeira, ultima, atual in linhas:
        print(f"\n📦 {prod}  ({n} registros, {d(primeira)} → {d(ultima)})")
        print(f"   menor: {formatar_reais(minimo)} | maior: {formatar_reais(maximo)} | "
              f"média: {formatar_reais(media)} | último: {formatar_reais(atual)}")


# ===========================================================================
# Motor de avaliação de mensagem (usado em produção e no --testar-filtro)
# ===========================================================================
def avaliar_mensagem(
    texto: str,
    grupo: str,
    links: list[str],
    db: sqlite3.Connection | None,
    link_post: str | None = None,
    registrar_no_banco: bool = True,
    data_historico: datetime | None = None,
) -> dict[str, Any] | None:
    """Avalia se a mensagem bateu alguma regra e monta o texto do alerta.

    Retorna None se não deve avisar; caso contrário retorna um dict com
    'aviso', 'chave_dedup', 'preco', 'motivos' e 'matches'.
    """
    if not texto or not texto.strip():
        return None

    norm = normalizar(texto)
    preco = extrair_preco(texto)
    link_principal = escolher_link_principal(links)

    motivos: list[str] = []
    matches: list[str] = []

    # 1) Palavras-chave diretas (avisa sempre que bater)
    for regra in PALAVRAS_CHAVE:
        if bateu_palavra_chave(norm, regra):
            label = rotulo_regra(regra)
            matches.append(label)
            motivos.append(f"🏷️ Palavra-chave: {label}")

    # 2) Produtos acompanhados (compara menor preço / teto opcional)
    for produto in PRODUTOS:
        chaves = produto.get("palavras_chave") or []
        if not bateu_palavra_chave(norm, chaves):
            continue

        nome = produto.get("nome") or " + ".join(chaves)
        teto = produto.get("teto_preco")
        minimo = menor_preco_ate_agora(db, nome) if db else None

        if preco is not None and db and registrar_no_banco:
            registrar_preco(db, nome, preco)

        eh_recorde = preco is not None and (minimo is None or preco < minimo)
        abaixo_do_teto = (
            preco is not None and teto is not None and preco <= float(teto)
        )

        if preco is None:
            if AVISAR_SEM_PRECO:
                matches.append(nome)
                motivos.append(f"🔥 {nome} (sem preço no texto)")
            else:
                log.info("[%s] sem preço no texto, ignorado", nome)
            continue

        if eh_recorde and minimo is not None:
            matches.append(nome)
            motivos.append(
                f"🏆 {nome}: menor preço até agora (antes: {formatar_reais(minimo)})"
            )
        elif eh_recorde:
            matches.append(nome)
            motivos.append(f"🏆 {nome}: primeiro preço registrado")
        elif abaixo_do_teto:
            matches.append(nome)
            motivos.append(
                f"✅ {nome}: abaixo do teto de {formatar_reais(float(teto))}"
            )
        else:
            log.info(
                "[%s] %s não é recorde (mínimo: %s), ignorado",
                nome,
                formatar_reais(preco),
                formatar_reais(minimo) if minimo is not None else "n/a",
            )
            continue

    if not motivos:
        return None

    chave_dedup = gerar_chave_dedup(link_principal, norm, preco)
    if db and ja_avisei(db, chave_dedup):
        log.info("Oferta já avisada anteriormente (%s), ignorada", chave_dedup)
        return None

    # Monta mensagem enxuta e legível para WhatsApp e Telegram
    trecho = texto.strip()
    if len(trecho) > 500:
        trecho = trecho[:497].rstrip() + "..."

    if data_historico is not None:
        data_local = _normalizar_utc(data_historico).astimezone()
        cabecalho = f"🕒 *ALERTA DO HISTÓRICO* ({data_local.strftime('%d/%m %H:%M')})"
    else:
        cabecalho = "🔔 *ALERTA DE PROMOÇÃO*"

    linhas = [cabecalho]
    linhas.extend(motivos)
    if preco is not None:
        linhas.append(f"💰 Preço detectado: {formatar_reais(preco)}")
    linhas.append(f"📣 Grupo: {grupo}")
    if link_principal:
        linhas.append(f"🔗 Link: {link_principal}")
    if link_post and link_post != link_principal:
        linhas.append(f"💬 Post no Telegram: {link_post}")
    linhas.append("")
    linhas.append(trecho)

    aviso = "\n".join(linhas)
    return {
        "aviso": aviso,
        "chave_dedup": chave_dedup,
        "preco": preco,
        "motivos": motivos,
        "matches": matches,
        "link": link_principal,
    }


# ===========================================================================
# Envio de notificação no WhatsApp (CallMeBot / Twilio)
# ===========================================================================
def _limpar_telefone(numero: str) -> str:
    limpo = re.sub(r"[^\d+]", "", numero.strip())
    if limpo and not limpo.startswith("+"):
        limpo = "+" + limpo
    return limpo


def _whatsapp_callmebot(texto: str) -> bool:
    if not MEU_WHATSAPP or not CALLMEBOT_APIKEY:
        log.warning(
            "CallMeBot não configurado: preencha MEU_WHATSAPP e CALLMEBOT_APIKEY no .env"
        )
        return False

    telefone = _limpar_telefone(MEU_WHATSAPP)
    # Limita o tamanho para não estourar URL GET do CallMeBot
    if len(texto) > 1200:
        texto = texto[:1197].rstrip() + "..."

    params = urllib.parse.urlencode(
        {"phone": telefone, "text": texto, "apikey": CALLMEBOT_APIKEY}
    )
    url = f"https://api.callmebot.com/whatsapp.php?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "bot-promocoes/1.0"})

    with urllib.request.urlopen(req, timeout=20) as resp:
        corpo = resp.read().decode("utf-8", errors="replace").strip()
        corpo_limpo = re.sub(r"<[^>]+>", " ", corpo)
        corpo_limpo = re.sub(r"\s+", " ", corpo_limpo).strip()
        corpo_lower = corpo_limpo.lower()

        if any(
            erro in corpo_lower
            for erro in ("invalid", "error", "not registered", "expired", "denied")
        ):
            log.error(
                "CallMeBot respondeu com erro (HTTP %s): %s",
                resp.status,
                corpo_limpo[:300],
            )
            return False

        log.info(
            "WhatsApp (CallMeBot) enviado (HTTP %s): %s",
            resp.status,
            corpo_limpo[:200],
        )
        return True


def _whatsapp_twilio(texto: str) -> bool:
    if not (MEU_WHATSAPP and TWILIO_SID and TWILIO_TOKEN and TWILIO_FROM):
        log.warning(
            "Twilio incompleto: preencha MEU_WHATSAPP, TWILIO_SID, TWILIO_TOKEN e TWILIO_FROM"
        )
        return False

    telefone = _limpar_telefone(MEU_WHATSAPP)
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Messages.json"
    dados = urllib.parse.urlencode(
        {"From": TWILIO_FROM, "To": f"whatsapp:{telefone}", "Body": texto}
    ).encode()
    auth = base64.b64encode(f"{TWILIO_SID}:{TWILIO_TOKEN}".encode()).decode()
    req = urllib.request.Request(
        url, data=dados, headers={"Authorization": f"Basic {auth}"}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        log.info("WhatsApp (Twilio) enviado: HTTP %s", resp.status)
        return True


def enviar_whatsapp_sync(texto: str) -> bool:
    if NOTIFY_WHATSAPP == "none":
        return False
    try:
        if NOTIFY_WHATSAPP == "callmebot":
            return _whatsapp_callmebot(texto)
        if NOTIFY_WHATSAPP == "twilio":
            return _whatsapp_twilio(texto)
        log.warning("NOTIFY_WHATSAPP inválido: %s", NOTIFY_WHATSAPP)
        return False
    except urllib.error.HTTPError as exc:
        detalhe = ""
        try:
            detalhe = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        log.error("Erro HTTP ao enviar WhatsApp (%s): %s", exc.code, detalhe or exc)
        return False
    except Exception as exc:  # noqa: BLE001
        log.error("Falha ao enviar WhatsApp: %s", exc)
        return False


async def enviar_whatsapp(texto: str) -> bool:
    """Executa o envio HTTP em thread separada para não travar o Telethon."""
    return await asyncio.to_thread(enviar_whatsapp_sync, texto)


# ===========================================================================
# Filtro de grupos/canais
# ===========================================================================
def _corresponde_filtro_chat(
    filtros: list[str | int], chat_id: int, titulo: str, username: str | None
) -> bool:
    titulo_norm = normalizar(titulo)
    user_norm = normalizar(username or "").lstrip("@")
    for item in filtros:
        if isinstance(item, int):
            if chat_id == item or abs(chat_id) == abs(item):
                return True
        else:
            alvo = normalizar(str(item)).lstrip("@")
            if not alvo:
                continue
            if alvo == str(chat_id) or (user_norm and alvo == user_norm):
                return True
            if alvo in titulo_norm:
                return True
    return False


def chat_permitido(chat_id: int, titulo: str, username: str | None) -> bool:
    if GRUPOS_IGNORADOS and _corresponde_filtro_chat(
        GRUPOS_IGNORADOS, chat_id, titulo, username
    ):
        return False
    if GRUPOS_MONITORADOS:
        return _corresponde_filtro_chat(
            GRUPOS_MONITORADOS, chat_id, titulo, username
        )
    return True


# ===========================================================================
# Cliente Telegram (Telethon)
# ===========================================================================
def _criar_cliente_telegram():
    if not TELEGRAM_API_ID or not TELEGRAM_API_HASH:
        log.error(
            "TELEGRAM_API_ID e TELEGRAM_API_HASH não configurados!\n"
            "1. Crie um arquivo .env copiando .env.example\n"
            "2. Pegue seu api_id e api_hash em https://my.telegram.org (API development tools)"
        )
        sys.exit(1)

    try:
        api_id = int(TELEGRAM_API_ID)
    except ValueError:
        log.error("TELEGRAM_API_ID precisa ser um número inteiro.")
        sys.exit(1)

    from telethon import TelegramClient

    session_path = os.path.join(BASE_DIR, TELEGRAM_SESSION)
    return TelegramClient(session_path, api_id, TELEGRAM_API_HASH)


async def listar_grupos() -> None:
    client = _criar_cliente_telegram()
    await client.start()
    print("\n=== Grupos e Canais da sua conta no Telegram ===\n")
    total = 0
    async for dialog in client.iter_dialogs():
        if dialog.is_group or dialog.is_channel:
            tipo = "Canal" if dialog.is_channel and not dialog.is_group else "Grupo"
            username = getattr(dialog.entity, "username", None)
            arroba = f" (@{username})" if username else ""
            print(f"[{tipo}] {dialog.name}{arroba} | ID: {dialog.id}")
            total += 1
    print(f"\nTotal encontrado: {total} grupos/canais.")
    await client.disconnect()


def _whatsapp_para_html(texto: str) -> str:
    """Converte o *negrito* estilo WhatsApp em <b> do Telegram, escapando o resto."""
    seguro = html.escape(texto, quote=False)
    return re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", seguro)


def enviar_telegram_bot_sync(texto: str) -> bool:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_BOT_CHAT_ID):
        log.warning("Bot do Telegram não configurado: falta TELEGRAM_BOT_TOKEN ou TELEGRAM_BOT_CHAT_ID no .env")
        return False
    dados = urllib.parse.urlencode({
        "chat_id": TELEGRAM_BOT_CHAT_ID,
        "text": _whatsapp_para_html(texto[:3800]),  # corta ANTES de virar HTML
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        with urllib.request.urlopen(url, data=dados, timeout=20) as resp:
            ok = bool(json.loads(resp.read()).get("ok"))
            log.info("Bot do Telegram: alerta enviado (ok=%s)", ok)
            return ok
    except urllib.error.HTTPError as exc:
        detalhe = exc.read().decode("utf-8", errors="replace")[:300]
        log.error("Bot Telegram HTTP %s: %s", exc.code, detalhe)
    except Exception as exc:  # noqa: BLE001
        log.error("Falha no bot do Telegram: %s", exc)
    return False

def enviar_ntfy_sync(texto: str, link: str | None = None) -> bool:
    if not NTFY_TOPICO:
        return False
    corpo = {"topic": NTFY_TOPICO, "title": "Alerta de promoção",
             "message": texto.replace("*", "")[:2000], "tags": ["moneybag"]}
    if link:
        corpo["click"] = link  # tocar na notificação abre a loja
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(corpo).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status == 200
    except Exception as exc:  # noqa: BLE001
        log.error("Falha no ntfy: %s", exc)
        return False

async def notificar(client, texto: str, link: str | None = None) -> bool:
    """Envia por todos os canais configurados; True se algum funcionou."""
    enviou = False
    if await asyncio.to_thread(enviar_telegram_bot_sync, texto):
        enviou = True
    if await asyncio.to_thread(enviar_ntfy_sync, texto, link):
        enviou = True
    if NOTIFY_WHATSAPP != "none" and await enviar_whatsapp(texto):
        enviou = True
    if NOTIFY_TELEGRAM_SAVED:
        try:
            await client.send_message("me", texto, link_preview=False)
            enviou = True
        except Exception as exc:  # noqa: BLE001
            log.warning("Falha nas Mensagens Salvas: %s", exc)
    return enviou

async def enviar_alerta(
    client, db: sqlite3.Connection, titulo: str, resultado: dict[str, Any]
) -> bool:
    """Envia o alerta pelos canais configurados e marca como avisado no banco."""
    aviso = resultado["aviso"]
    enviou_algo = await notificar(client, aviso, resultado.get("link"))

    if enviou_algo:
        marcar_avisado(db, resultado["chave_dedup"])
        log.info(
            "ALERTA ENVIADO | Grupo: %s | Match: %s | Preço: %s",
            titulo,
            ", ".join(resultado["matches"]),
            formatar_reais(resultado["preco"])
            if resultado["preco"] is not None
            else "sem preço",
        )
    else:
        log.warning(
            "Match detectado (%s), mas nenhum canal de aviso conseguiu enviar.",
            ", ".join(resultado["matches"]),
        )
    return enviou_algo


def selecionar_alertas_historico(
    pendencias: list[dict[str, Any]], max_alertas: int = HISTORICO_MAX_ALERTAS
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separa os alertas individuais a enviar (mais recentes) e o excedente para resumo."""
    ordenadas = sorted(pendencias, key=lambda item: item["data"])
    if max_alertas <= 0 or len(ordenadas) <= max_alertas:
        return ordenadas, []
    return ordenadas[-max_alertas:], ordenadas[:-max_alertas]


def montar_resumo_historico(excedentes: list[dict[str, Any]]) -> str:
    linhas = [
        f"📋 *RESUMO DO HISTÓRICO* (+{len(excedentes)} alertas mais antigos nas últimas {BUSCAR_HISTORICO_HORAS}h)"
    ]
    for item in excedentes[-12:]:
        res = item["resultado"]
        data_str = _normalizar_utc(item["data"]).astimezone().strftime("%d/%m %H:%M")
        preco_str = (
            f" — {formatar_reais(res['preco'])}" if res["preco"] is not None else ""
        )
        matches_str = ", ".join(res["matches"])
        linhas.append(f"• [{data_str}] {item['titulo']}: {matches_str}{preco_str}")
    if len(excedentes) > 12:
        linhas.append(f"... e mais {len(excedentes) - 12} ofertas mais antigas.")
    return "\n".join(linhas)


async def verificar_historico(client, db: sqlite3.Connection) -> None:
    """Varre mensagens postadas enquanto o bot esteve offline (máximo de BUSCAR_HISTORICO_HORAS)."""
    agora_utc = datetime.now(timezone.utc)
    log.info(
        "Verificando histórico dos canais monitorados (máx. últimas %sh)...",
        BUSCAR_HISTORICO_HORAS,
    )

    pendencias: list[dict[str, Any]] = []
    chaves_lote: set[str] = set()
    canais_lidos = 0
    mensagens_lidas = 0

    async for dialog in client.iter_dialogs():
        if not (dialog.is_group or dialog.is_channel):
            continue

        username = getattr(dialog.entity, "username", None)
        titulo = dialog.name or username or f"chat_{dialog.id}"
        if not chat_permitido(dialog.id, titulo, username):
            continue

        canais_lidos += 1
        estado = obter_estado_canal(db, dialog.id)
        ultimo_msg_id = estado[0] if estado else 0
        ultima_data = estado[1] if estado else None
        corte = calcular_corte_historico(ultima_data, agora_utc, BUSCAR_HISTORICO_HORAS)

        msgs_novas = []
        async for msg in client.iter_messages(
            dialog.entity, limit=HISTORICO_MAX_MENSAGENS_POR_CANAL
        ):
            if not msg.date:
                continue
            msg_utc = _normalizar_utc(msg.date)
            if ultimo_msg_id and msg.id <= ultimo_msg_id:
                break
            if msg_utc < corte:
                break
            msgs_novas.append(msg)

        if msgs_novas:
            # Atualiza o checkpoint com a mensagem mais recente vista neste canal
            atualizar_estado_canal(db, dialog.id, msgs_novas[0].id, msgs_novas[0].date)
            msgs_novas.reverse()  # processa da mais antiga para a mais nova
            mensagens_lidas += len(msgs_novas)

            for msg in msgs_novas:
                texto = msg.raw_text or ""
                if not texto.strip():
                    continue
                coletar_de_mensagem(db, msg, dialog.id, titulo, username)
                links = extrair_links_mensagem(msg, texto)
                link_post = f"https://t.me/{username}/{msg.id}" if username else None
                resultado = avaliar_mensagem(
                    texto=texto,
                    grupo=titulo,
                    links=links,
                    db=db,
                    link_post=link_post,
                    registrar_no_banco=True,
                    data_historico=msg.date,
                )
                if not resultado:
                    continue
                if resultado["chave_dedup"] in chaves_lote:
                    continue
                chaves_lote.add(resultado["chave_dedup"])
                pendencias.append(
                    {
                        "titulo": titulo,
                        "resultado": resultado,
                        "data": _normalizar_utc(msg.date),
                    }
                )
            db.commit()  # grava a série histórica coletada neste canal
        elif estado is None and getattr(dialog, "message", None):
            # Primeira execução sem msgs novas na janela: grava o ponto atual
            atualizar_estado_canal(
                db,
                dialog.id,
                dialog.message.id,
                dialog.message.date or agora_utc,
            )

    if not pendencias:
        log.info(
            "Histórico verificado (%d canais, %d mensagens novas): nenhum match pendente.",
            canais_lidos,
            mensagens_lidas,
        )
        return

    para_enviar, excedentes = selecionar_alertas_historico(
        pendencias, HISTORICO_MAX_ALERTAS
    )
    log.info(
        "Histórico: %d match(es) encontrado(s) — enviando %d alerta(s) com pausa de %.1fs entre envios%s.",
        len(pendencias),
        len(para_enviar),
        HISTORICO_PAUSA_ENVIO_SEGUNDOS,
        f" (+1 resumo de {len(excedentes)} mais antigos)" if excedentes else "",
    )

    for idx, item in enumerate(para_enviar):
        if idx > 0 and HISTORICO_PAUSA_ENVIO_SEGUNDOS > 0:
            await asyncio.sleep(HISTORICO_PAUSA_ENVIO_SEGUNDOS)
        await enviar_alerta(client, db, item["titulo"], item["resultado"])

    if excedentes:
        if HISTORICO_PAUSA_ENVIO_SEGUNDOS > 0:
            await asyncio.sleep(HISTORICO_PAUSA_ENVIO_SEGUNDOS)
        resumo = montar_resumo_historico(excedentes)
        enviou_resumo = await notificar(client, resumo)
        if enviou_resumo:
            for item in excedentes:
                marcar_avisado(db, item["resultado"]["chave_dedup"])
            log.info("Resumo de %d alertas antigos enviado.", len(excedentes))


async def iniciar_monitoramento(buscar_historico: bool = BUSCAR_HISTORICO_AO_INICIAR) -> None:
    if not PALAVRAS_CHAVE and not PRODUTOS:
        log.warning(
            "Nenhuma palavra-chave ou produto configurado em PALAVRAS_CHAVE / PRODUTOS!"
        )

    from telethon import events

    db = init_db()
    client = _criar_cliente_telegram()

    await client.start()
    me = await client.get_me()
    nome_conta = f"{me.first_name or ''} {me.last_name or ''}".strip() or me.username
    log.info("Conectado no Telegram como: %s", nome_conta)
    log.info("Palavras-chave diretas: %s", PALAVRAS_CHAVE)
    log.info(
        "Produtos monitorados: %s", [p.get("nome") for p in PRODUTOS]
    )
    log.info(
        "Avisos: WhatsApp=%s | Mensagens Salvas Telegram=%s",
        NOTIFY_WHATSAPP,
        NOTIFY_TELEGRAM_SAVED,
    )

    if buscar_historico:
        try:
            await verificar_historico(client, db)
        except Exception as exc:  # noqa: BLE001
            log.warning("Erro ao verificar histórico (seguindo para escuta ao vivo): %s", exc)

    @client.on(events.NewMessage())
    async def ao_receber_mensagem(event):
        # Escuta apenas grupos e canais (ignora conversas privadas / Mensagens Salvas)
        if not (event.is_group or event.is_channel):
            return

        chat = await event.get_chat()
        titulo = (
            getattr(chat, "title", None)
            or getattr(chat, "username", None)
            or f"chat_{event.chat_id}"
        )
        username = getattr(chat, "username", None)

        if not chat_permitido(event.chat_id, titulo, username):
            return

        if event.message and event.message.date:
            atualizar_estado_canal(
                db, event.chat_id, event.message.id, event.message.date
            )

        texto = event.raw_text or ""
        if not texto.strip():
            return

        if coletar_de_mensagem(db, event.message, event.chat_id, titulo, username):
            db.commit()

        links = extrair_links_mensagem(event.message, texto)
        link_post = (
            f"https://t.me/{username}/{event.message.id}" if username else None
        )

        resultado = avaliar_mensagem(
            texto=texto,
            grupo=titulo,
            links=links,
            db=db,
            link_post=link_post,
            registrar_no_banco=True,
        )
        if not resultado:
            return

        await enviar_alerta(client, db, titulo, resultado)

    log.info("Monitorando grupos e canais ao vivo... (Ctrl+C para parar)")

    try:
        await client.run_until_disconnected()
    finally:
        db.close()


# ===========================================================================
# CLI
# ===========================================================================
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Monitor de promoções no Telegram com aviso no WhatsApp."
    )
    parser.add_argument(
        "--testar-whatsapp",
        action="store_true",
        help="Envia uma mensagem de teste no seu WhatsApp via CallMeBot/Twilio.",
    )
    parser.add_argument(
        "--testar-telegram",
        action="store_true",
        help="Envia uma mensagem de teste pelo bot do Telegram (BotFather).",
    )
    parser.add_argument(
        "--testar-filtro",
        metavar="TEXTO",
        help="Simula uma mensagem de promoção e mostra se daria match (offline).",
    )
    parser.add_argument(
        "--listar-grupos",
        action="store_true",
        help="Lista todos os grupos e canais em que sua conta do Telegram está.",
    )
    coleta = parser.add_argument_group(
        "coleta de preços para análise (grava em historico_precos, sem enviar alertas)"
    )
    coleta.add_argument("--coletar", action="store_true",
                        help="Varre o histórico dos canais e grava os preços encontrados.")
    coleta.add_argument("--ultimas-horas", type=float, metavar="H",
                        help="Janela de busca: últimas H horas (padrão: 24).")
    coleta.add_argument("--desde", metavar="DATA",
                        help="Início da janela (AAAA-MM-DD ou DD/MM/AAAA). Ignora --ultimas-horas.")
    coleta.add_argument("--ate", metavar="DATA",
                        help="Fim da janela (padrão: agora).")
    coleta.add_argument("--canal", action="append", metavar="CANAL",
                        help="Só este canal (@username, ID ou trecho do nome). Pode repetir.")
    coleta.add_argument("--produto", metavar="NOME",
                        help="Só produtos de PRODUTOS cujo nome contém NOME (vale p/ --resumo e --exportar).")
    coleta.add_argument("--busca", metavar="TERMOS",
                        help='Busca avulsa, sem estar em PRODUTOS. Ex.: --busca "ssd nvme 1tb".')
    coleta.add_argument("--max-mensagens", type=int, default=5000, metavar="N",
                        help="Máximo de mensagens lidas por canal (padrão: 5000).")
    coleta.add_argument("--exportar", metavar="ARQUIVO.csv",
                        help="Exporta a série histórica para CSV (abre no Excel).")
    coleta.add_argument("--resumo", action="store_true",
                        help="Mostra menor/maior/média/último preço de cada produto.")
    parser.add_argument(
        "--sem-historico",
        action="store_true",
        help="Inicia monitorando apenas ao vivo, sem varrer o histórico offline.",
    )
    args = parser.parse_args()

    if args.testar_whatsapp:
        ok = enviar_whatsapp_sync(
            "🔔 Teste do Bot de Promoções! Se você recebeu isso, o CallMeBot está funcionando perfeitamente."
        )
        sys.exit(0 if ok else 1)

    if args.testar_telegram:
        ok = enviar_telegram_bot_sync("🔔 *Teste do Bot de Promoções!* Se chegou, o bot do Telegram está funcionando.")
        print("✅ Enviado!" if ok else "❌ Falhou — veja a mensagem de erro acima.")
        sys.exit(0 if ok else 1)

    if args.testar_filtro:
        links = extrair_links_texto(args.testar_filtro)
        resultado = avaliar_mensagem(
            texto=args.testar_filtro,
            grupo="Grupo de Teste",
            links=links,
            db=None,
            registrar_no_banco=False,
        )
        if resultado:
            print("\n✅ DEU MATCH! Mensagem que seria enviada:\n")
            print(resultado["aviso"])
        else:
            print("\n❌ NÃO deu match com as regras atuais.")
            preco = extrair_preco(args.testar_filtro)
            print(f"   Preço detectado: {formatar_reais(preco) if preco else 'nenhum'}")
        return

    if args.listar_grupos:
        asyncio.run(listar_grupos())
        return

    if args.coletar:
        asyncio.run(coletar_historico(args))
        return

    if args.exportar:
        exportar_csv(args.exportar, args.busca or args.produto)
        return

    if args.resumo:
        mostrar_resumo(args.busca or args.produto)
        return

    asyncio.run(
        iniciar_monitoramento(
            buscar_historico=BUSCAR_HISTORICO_AO_INICIAR and not args.sem_historico
        )
    )


if __name__ == "__main__":
    main()