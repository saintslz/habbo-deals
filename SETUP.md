HABBO DEAL TRACKER - SETUP (about 10 minutes, all free, nothing runs on your computer)

What you get: a website you can open any time (phone or PC) with the deals table. It collects prices
by itself every 2 hours on GitHub's servers, keeps up to 6 months of history, and sends a push
notification to your phone when a strong deal appears.

1. Make a free account at github.com, then click "New repository".
   Name it habbo-deals, choose PUBLIC (public is what makes it free), tick nothing else, Create.

2. Click "uploading an existing file". Unzip this folder first, then drag these into the page:
      collector.py   config.json   SETUP.md   and the folder   web
   (drag the whole "web" folder so web/index.html keeps its place). Click "Commit changes".

3. Still in the repo: Add file > Create new file. In the name box type exactly:
      .github/workflows/scan.yml
   Open PASTE-THIS-into-github-as-scan.yml from this folder, copy everything, paste it in,
   and click "Commit changes".

4. Settings > Pages > under "Build and deployment" set Source to "GitHub Actions".

5. Notifications (pick one or both):
   - Phone push: install the free "ntfy" app, tap +, and subscribe to a topic name only you know,
     e.g. habbo-deals-k3x9q7w2 (make up your own random one).
     Then on GitHub: Settings > Secrets and variables > Actions > New repository secret
     Name: NTFY_TOPIC    Value: the same topic name.
   - Discord: make a webhook in a private channel, save its URL as a secret named DISCORD_WEBHOOK.

6. Click the "Actions" tab > "Habbo scan" > "Run workflow". The first run scans every item and takes
   up to about an hour. After that it runs by itself every 2 hours.
   Your site: https://YOUR-GITHUB-USERNAME.github.io/habbo-deals/   (bookmark it)

Notes
- Change what counts as a deal in config.json (click it on GitHub > pencil icon).
- The site is public to anyone with the link, and it only shows market prices.
- If Habbo blocks GitHub's servers, you'll get a "can't reach Habbo" notification once a day.
