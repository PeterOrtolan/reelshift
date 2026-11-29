# PAUSED BOTS — DO NOT START (user request)

Date: 2026-11-28 18:19 (VPS host time)
Requested by: user (stop activity until they say to resume)

## Paused bots (5)

| Bot @username        | Container                  | Deployment dir                              |
|----------------------|----------------------------|---------------------------------------------|
| @Bindilondon_bot     | reelshift-graph-bindilondon | /opt/reelshift-graph/deployments/bindilondon |
| @Miguelreelsbot_bot  | reelshift-graph-miguel      | /opt/reelshift-graph/deployments/miguel      |
| @Leoadonisreels_bot  | reelshift-graph-leoadonis   | /opt/reelshift-graph/deployments/leoadonis   |
| @Travisreelbot_bot   | reelshift-graph-travis      | /opt/reelshift-graph/deployments/travis      |
| @Elviegraph_bot      | reelshift-graph-elvie       | /opt/elvie-graph                             |

## What was done to each (so they do NOT auto-resume on restart)

1. `docker stop <container>`
2. `docker update --restart=no <container>`  (won't auto-start on daemon/host reboot)
3. `state/loop_state.json` -> `active=false`  (campaign loop disabled; original backed up as loop_state.json.running)
4. `state/today.json` -> renamed to `state/today.json.paused`  (no scheduled posts to rehydrate/fire)
5. `PAUSED_BY_AGENT.txt` marker written in the deployment dir + /data

## How to resume a bot (when the user says to)

```
docker update --restart=unless-stopped <container>
# restore loop state:
cp <deploy>/state/loop_state.json.running <deploy>/state/loop_state.json   # (or set active=true, or re-run /igcampaign)
# restore today's queue (or let /igcampaign rebuild fresh):
mv <deploy>/state/today.json.paused <deploy>/state/today.json
docker start <container>
```

## @igtradingposts_bot — NOT YET PAUSED

The user also asked to pause @igtradingposts_bot, but it could NOT be located among the
~36 containers on this VPS. Containers checked (bot username confirmed via getMe, none match):
- All 19 reelshift-graph-* deployments (usernames: Andreasgraphapi, Annagraph, annateest,
  Annanew_bot, Bindilondon, ColeIGaccounts, Cristianoreels, Danireels, Imi26, Kaiceyreels,
  Leoadonisreels, Miguelreelsbot, Nenenewbot, Neneagencyvabot1, Nurioreels, Reelstestttbot,
  sallyparkerva, Sallyteettst, Travisreelbot, Elviegraph).
- Non-reelshift bots: ReelShiftMasterBot, venus_liqbot, FlashloansArb_bot, MarcModelBot,
  MarcRoseAgencyBot, marcroseagency2bot, RoseModelBot, ReelsShiftBot, Neneva2bot,
  Neneagencybot, Nenevabot, MarcRoseAgency3bot.
- deriv_bot (deriv_bot/admin_bot/net_bot), skyshift (skyshift_bot), ig-model-bot (no TG token).

Unverified candidates (could not confirm username — token invalid / custom local API / crash-looping):
- reelshift_rose2 — running but BROKEN (telegram.error.InvalidToken: Unauthorized; not posting)
- reelshift_marc2 — crash-looping (Restarting; not posting)

If @igtradingposts_bot is one of these or lives on another server, tell the agent which
container/host and it will be paused the same way.
