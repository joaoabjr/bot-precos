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
"""

from __future__ import annotations

import argparse
import asyncio
import base64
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
from typing import Any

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
        "nome": "Monitor LG 21'",
        "palavras_chave": ["monitor", "21", "lg"],
        "teto_preco": None,
    },
    {
        "nome": "Monitor AOC 21'",
        "palavras_chave": ["monitor", "21", "aoc"],
        "teto_preco": None,
    },
    {
        "nome": "Monitor Samsung 21'",
        "palavras_chave": ["monitor", "21", "samsung"],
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
    -1001836277485,  # promoções para pobres
    -1001552508582,  # Flávio das Promos (@flaviodaspromos)
    -1001825680721,  # Promotom (@promotom)
    -1002382962051,  # CJ - Promoções
    -1002589378567,  # Promotom Cupons (@promotomcupons)
    -1001904527261,  # juao - cupons (@juaocupons)
    -1001823871632,  # Estação Ofertas (@estacaoj)
    # Descomente abaixo se algum destes também for de promoções:
    -1001985767667,  # Canal do Vitto (@vittozao)
    # -1001969650035,  # Caixa de Pandora
]

# Opcional: grupos/canais que o bot deve ignorar (ex.: família, trabalho).
GRUPOS_IGNORADOS: list[str | int] = []

# ===========================================================================
# Credenciais e notificações (lidas do arquivo .env)
# ===========================================================================
TELEGRAM_API_ID = os.environ.get("TELEGRAM_API_ID", "").strip()
TELEGRAM_API_HASH = os.environ.get("TELEGRAM_API_HASH", "").strip()
TELEGRAM_SESSION = os.environ.get("TELEGRAM_SESSION", "sessao_telegram").strip()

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
    r"|(?:cupom|desconto|cashback|economi[az]\w*|off|acima)\s*(?:de\s*)?r\$\s*[\d.,]+"
    r"|r\$\s*[\d.,]+\s*(?:de\s*desconto|off|de\s*cashback)"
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


def bateu_palavra_chave(norm: str, regra: str | list[str]) -> bool:
    if isinstance(regra, str):
        termo = normalizar(regra)
        return bool(termo) and termo in norm
    termos = [normalizar(t) for t in regra if normalizar(t)]
    return bool(termos) and all(t in norm for t in termos)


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

    linhas = ["🔔 *ALERTA DE PROMOÇÃO*"]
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


async def iniciar_monitoramento() -> None:
    if not PALAVRAS_CHAVE and not PRODUTOS:
        log.warning(
            "Nenhuma palavra-chave ou produto configurado em PALAVRAS_CHAVE / PRODUTOS!"
        )

    from telethon import events

    db = init_db()
    client = _criar_cliente_telegram()

    @client.on(events.NewMessage())
    async def ao_receber_mensagem(event):
        # Escuta apenas grupos e canais (ignora conversas privadas / Mensagens Salvas)
        if not (event.is_group or event.is_channel):
            return

        texto = event.raw_text or ""
        if not texto.strip():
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

        aviso = resultado["aviso"]
        enviou_algo = False

        if NOTIFY_WHATSAPP != "none":
            if await enviar_whatsapp(aviso):
                enviou_algo = True

        if NOTIFY_TELEGRAM_SAVED:
            try:
                await client.send_message("me", aviso, link_preview=False)
                enviou_algo = True
                log.info("Cópia enviada para suas Mensagens Salvas no Telegram.")
            except Exception as exc:  # noqa: BLE001
                log.warning("Falha ao enviar para Mensagens Salvas: %s", exc)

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
    log.info("Monitorando grupos e canais... (Ctrl+C para parar)")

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
        "--testar-filtro",
        metavar="TEXTO",
        help="Simula uma mensagem de promoção e mostra se daria match (offline).",
    )
    parser.add_argument(
        "--listar-grupos",
        action="store_true",
        help="Lista todos os grupos e canais em que sua conta do Telegram está.",
    )
    args = parser.parse_args()

    if args.testar_whatsapp:
        ok = enviar_whatsapp_sync(
            "🔔 Teste do Bot de Promoções! Se você recebeu isso, o CallMeBot está funcionando perfeitamente."
        )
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

    asyncio.run(iniciar_monitoramento())


if __name__ == "__main__":
    main()
