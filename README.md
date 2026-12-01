# sleeperbuild
SleeperBuild: NFL player prop research, slip builder and live slip tracker

## Phone alerts (optional)

Real notifications on your phone, even with the app closed: legs hitting, slips
cashing, a player on your slip ruled out, and big line moves before kickoff.

How it works: a tiny free Cloudflare server (`push/worker.js`) remembers which
phones turned alerts on and the slips they track. The GitHub update (every
10-30 minutes, more often during games) runs `notify.py`, which checks those
slips against live ESPN box scores, injuries and PrizePicks lines, and sends
the alerts. `push/setup_push.py` sets the server up automatically.

To turn it on, add one GitHub secret:
1. Make a free Cloudflare account and verify your email.
2. Cloudflare → My Profile → API Tokens → Create Token → "Edit Cloudflare Workers"
   template → pick your account (and "All zones") → Create Token → copy it.
3. GitHub repo → Settings → Secrets and variables → Actions → New repository
   secret: name `CLOUDFLARE_API_TOKEN`, paste the token.
The next update builds the server, and a 🔔 switch shows up in My Slips.
