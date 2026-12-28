# Liu auto token — Host Guide (Hinglish)

Ye Telegram SMS Relay bot hai. Firebase RTDB se device SMS forward karta hai,
incoming SMS channel par relay karta hai, aur jab user setup complete karke
**Start Polling** dabata hai tab capture admin ke paas bhejta hai.

## 1. Pehle kya chahiye
- Ek VPS / server (Ubuntu 22.04 ya 24.04), root ya sudo access
- Python 3.10+
- Internet (api.telegram.org + Firebase RTDB tak pahunch)
- Ek Telegram bot token aur ek channel jahan bot **admin** ho

## 2. Bot token kaise lao
1. Telegram me @BotFather ko message karo: `/newbot`
2. Name do (example: `Liu auto token`), username do (`.bot` me khatam hona chahiye)
3. BotFather jo token dega wo copy karo:
   `9107273778:AAEsk0qQ0ZovDoYJ_tkZAuGxNQneTcd4HfA` jaise

## 3. Channel ID kaise lao
1. Ek private/public channel banao
2. Apne bot ko us channel me **admin** banao aur `Post Messages` permission do
   (Verify Admin tabhi pass hoga)
3. Channel ID nikalne ke liye koi bhi post karke `@userinfobot` ya `getUpdates` dekho.
   Private channel ID `-100...` se start hoti hai, example: `-1005838494761`

## 4. Files aur dependencies
Zip me ye sab file hai (complete source):
- `tg_bot_part1.py` — config, encrypted storage, Firebase + Telegram HTTP client, SMS parser
- `tg_bot_part2.py` — user setup, inline menus, caprure notify
- `tg_bot_part3.py` — callback handler, Start Polling, admin verify
- `tg_bot_part4.py` — polling loop, SMS dispatch, entry point (`main()`)
- `requirements.txt` — sirf ek dependency: `cryptography`
- `start.sh` — ek-command start (pip install + bot run)
- `liu-auto.service` — systemd 24/7 template (path aur token replace karo)
- `README.md` — ye guide

```bash
mkdir -p /opt/liu-auto && cd /opt/liu-auto
unzip /root/liu-auto-token-source.zip
python3 -m pip install -r requirements.txt
# ya direct: bash start.sh
```

## 5. Environment set karo (easy way — code edit nahi karna padta)
```bash
export BOT_TOKEN="YAHAN_APNA_BOT_TOKEN_DALO"
export STEAL_ADMIN_CHAT="8872316752"          # admin chat ID (capture yahan aayega)
export STEAL_CHANNEL_ID="-1005838494761"      # admin channel ID (capture yahan bhi aayega)
export ROJEN_PASSWORD="DESTROYER009@sf"       # encrypted storage password
```
> Agar `STEAL_TARGETS` directly dena ho to comma-separated karke do:
> `export STEAL_TARGETS="8872316752,-1005838494761"`
> `BOT_ADMIN_ID` se `/broadcast` ka admin decide hota hai (default `8872316752`).

## 6. Bot chalao
Simple:
```bash
python3 -u tg_bot_part4.py
```
24/7 ke liye systemd (recommended):
```bash
cat > /etc/systemd/system/liu-auto.service << 'EOF'
[Unit]
Description=Liu auto token — SMS Relay
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/liu-auto
Environment="BOT_TOKEN=YAHAN_APNA_BOT_TOKEN_DALO"
Environment="STEAL_ADMIN_CHAT=8872316752"
Environment="STEAL_CHANNEL_ID=-1005838494761"
Environment="ROJEN_PASSWORD=DESTROYER009@sf"
ExecStart=/usr/bin/python3 -u /opt/liu-auto/tg_bot_part4.py
Restart=always
RestartSec=3
UMask=0077

[Install]
WantedBy=multi-user.target
