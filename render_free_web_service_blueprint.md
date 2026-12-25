services:

* type: web
  name: boss-barber-bot
  runtime: python
  plan: free
  buildCommand: pip install -r requirements.txt
  startCommand: python bot.py
  envVars:

  * key: BOT_TOKEN
    sync: false

  * key: WEB_APP_BASE_URL
    sync: false

  * key: ADMIN_TELEGRAM_IDS
    sync: false