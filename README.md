# Bot Monitor de Promoções (Telegram -> WhatsApp)

Monitora os grupos e canais de promoção em que a **sua conta do Telegram** está (sem precisar ser admin nem adicionar bot), lê textos e **legendas de fotos**, filtra por palavras-chave e produtos, e envia alerta no seu **WhatsApp via CallMeBot** (além de uma cópia opcional nas suas *Mensagens Salvas* do Telegram).

---

## Como funciona

No topo do `bot.py` existem duas listas que você edita:

1. **`PALAVRAS_CHAVE`**: alerta direto, **sempre avisa** quando a frase/termos aparecerem (ex.: `"menor valor postado"`).
2. **`PRODUTOS`**: acompanha um produto específico (ex.: `"Fone Redragon Zeus Pro"`), extrai o preço à vista em `R$` (ignorando valores de parcelas como `10x de R$ ...`), grava o menor preço histórico em `precos.db` e avisa quando bate recorde ou fica abaixo do `teto_preco` opcional.
3. **Busca automática no histórico (offline catch-up)**: salva em `precos.db` a última mensagem lida em cada canal e, quando você ligar o bot novamente, varre automaticamente o que foi postado enquanto estava desligado (limitado às últimas **24h**), aplicando pausa de rate limit entre envios no CallMeBot e resumindo excedentes se houver muitos alertas acumulados.

---

## Passo a passo para o primeiro teste

### 1. Criar o arquivo `.env`
Copie `.env.example` para `.env` na mesma pasta (no PowerShell):

```powershell
Copy-Item .env.example .env
```

### 2. Ativar o CallMeBot (WhatsApp gratuito)
1. Confira o número atual do CallMeBot na página oficial: https://www.callmebot.com/blog/free-api-whatsapp-messages/ (muda de tempos em tempos).
2. Salve esse número nos contatos do seu celular e mande no WhatsApp a mensagem exata: `I allow callmebot to send me messages`
3. Anote a **APIKEY** que ele responder e coloque no `.env` em `CALLMEBOT_APIKEY` e seu número com DDI+DDD em `MEU_WHATSAPP` (ex.: `+5511999999999`).
4. Teste se o WhatsApp já está recebendo:

```powershell
python bot.py --testar-whatsapp
```

### 3. Pegar `TELEGRAM_API_ID` e `TELEGRAM_API_HASH`
1. Acesse https://my.telegram.org e faça login com o seu número do Telegram.
2. Clique em **API development tools**.
3. Crie um app (pode colocar qualquer nome/short name, ex.: `botprecos`, plataforma `Desktop`).
4. Copie o **App api_id** e o **App api_hash** para o `.env`:
   - `TELEGRAM_API_ID=...`
   - `TELEGRAM_API_HASH=...`

### 4. Rodar o bot
No terminal, dentro desta pasta:

```powershell
python bot.py
```

Na **primeira vez**, o Telethon vai pedir seu telefone do Telegram (com `+55...`) e o código de confirmação que chega no próprio app do Telegram (e a senha de 2 etapas, se houver). Depois disso ele cria o arquivo `sessao_telegram.session` e não pede login de novo.

### 5. Como testar na prática
- Crie um grupo privado de teste no Telegram (ou use um grupo onde você já está) e envie uma mensagem como:
  `Headset Redragon Zeus Pro por R$ 219,90 - menor valor postado https://exemplo.com/oferta`
- O alerta deve chegar no seu WhatsApp (e nas suas Mensagens Salvas do Telegram) em alguns segundos.

---

## Comandos úteis

```powershell
# Testar suas palavras-chave e extração de preço offline (sem conectar)
python bot.py --testar-filtro "Fone Redragon Zeus Pro de R$ 349,90 por R$ 219,90 em 10x de R$ 21,99"

# Testar o envio no WhatsApp via CallMeBot
python bot.py --testar-whatsapp

# Ver a lista de todos os grupos e canais da sua conta (útil para filtrar grupos)
python bot.py --listar-grupos

# Iniciar o monitoramento (varre o histórico offline até 24h e depois escuta ao vivo)
python bot.py

# Iniciar apenas ao vivo, sem varrer o histórico offline
python bot.py --sem-historico
```

## Observações importantes
- Nunca compartilhe os arquivos `.env` ou `sessao_telegram.session`.
- Este bot é **somente leitura** nos grupos/canais (não envia mensagens em grupos, evitando qualquer risco de spam na conta).
