# sleeperbuild
CrazyBuild: NFL player prop research, slip builder and live slip tracker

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

## Faster updates (10-minute timer)

GitHub's own schedule often only runs the update every ~2 hours. The alerts
server can start it instead: every 10 minutes during games, every 30 otherwise.
Needs phone alerts set up first, then one more GitHub secret:
1. GitHub → your picture → Settings → Developer settings → Personal access tokens
   → Fine-grained tokens → Generate new token.
2. Name it `crazybuild-timer`, expiration 1 year, Repository access: "Only select
   repositories" → `sleeperbuild`. Permissions → Repository → Actions: Read and write.
   Generate, copy it.
3. Repo → Settings → Secrets and variables → Actions → New repository secret:
   name `GH_DISPATCH_TOKEN`, paste the token.
The next update turns the timer on. Check it at `<alerts server>/timer`.

## Sign in with Google (profiles that sync)

Lets people sign in on their Profile page so their slips, record and avatar
follow them to every phone and computer. Signing in is optional; the app works
the same without it. It runs on the same alerts server, so phone alerts
(above) have to be on first.

1. Go to https://console.cloud.google.com, make a project called CrazyBuild.
2. Open **Google Auth Platform** and click **Get started**: app name
   CrazyBuild, your email as support email, audience **External**, your email
   as contact, then **Create**.
3. Open **Clients**, then **Create client**: type **Web application**. Under
   **Authorized JavaScript origins** add `https://antcwtd4-gif.github.io`,
   then **Create**. Copy the **Client ID** (it ends in `.apps.googleusercontent.com`).
4. Open **Audience** and click **Publish app**, so friends can sign in too.
   (It only asks Google for a name and picture, so no review is needed.)
5. In this repo: **Settings > Secrets and variables > Actions > New
   repository secret**, name `GOOGLE_CLIENT_ID`, paste the Client ID.

The next update turns it on. What's stored: Google's account number for the
person, their name and picture, and their CrazyBuild slips and avatar. No
passwords and no email.
