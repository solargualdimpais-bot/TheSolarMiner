# Automation market review and SolarMiner comparison

Reviewed 2026-12-07 against the current Gateway 0.6.313 implementation and official platform documentation. This is a comparison of public functionality and observable SolarMiner behavior, not reverse engineering of proprietary internals.

## Reference patterns

| Platform | Publicly documented automation capabilities | Transferable pattern |
| --- | --- | --- |
| Home Assistant | Event, device-state, time, sun, button/tag and webhook triggers; conditions; action sequences; per-run traces and trigger IDs. | Make trigger, condition, action and run trace separate concepts; preserve the exact trigger and branch used for each run. |
| SmartThings | Distinguishes manually run scenes from automatic rules; rules contain conditions and one or more actions; the app has capabilities beyond the public Rules API. | Keep manual scenes and automatic rules distinct, and do not promise cloud/device capabilities absent from the Gateway. |
| Apple Home | Automations can start on time, location, sensor detection, or accessory changes and can run scenes/accessories; supports testing before saving. | Validate an automation and its actual targets before enabling. Location/presence requires a home hub and location services. |
| Google Home | Uses starters, conditions and actions; validates scripts before activation; exposes automation logs and device-support checks. | Validate before activation, clearly surface unsupported capabilities, and retain a readable execution log. |
| Alexa | Routines use an event starter and multiple actions, with options such as time, voice, alarms, smart-home events, and presence depending on account/device support. | Treat these as integrations with explicit service/device prerequisites, not generic local features. |
| Tuya / Smart Life | Scene linkage uses device data points as conditions and executes configured data-point actions. | Keep condition and command tied to declared device capabilities and the actual transport available. |

## What the Gateway already provides

- Persistent, Gateway-local rules with manual, fixed-time, sunrise/sunset, Tuya-state, Shelly-state and weather starters.
- Multiple starters with any/all logic; nested AND/OR/NOT conditions; time windows and additional validity conditions.
- IF/ELSE, bounded waits, delays, repeats, safe parallel device commands, local execution-history notices, and actions to control Tuya/Shelly devices or other rules.
- Owner authorization, local-only device control, freshness checks, a single in-flight sequence per rule, durable action queues, retries, and bounded execution history with per-run trigger/condition evidence.
- Presence starters remain intentionally excluded, as requested. Alarm, emergency-alert, voice-assistant, cloud scenes, and phone push notifications have no local source/service in this Gateway and must not be represented as working integrations.

## Concrete defect fixed in 0.6.311

When a rule with a bounded time window used an IF/ELSE action, the Gateway saved the initial device state but discarded which conditional branch had actually run. On leaving the window it tried to derive the restoration command from the original conditional tree, which contains no top-level switch action. The rule could therefore leave a device in the temporary state. The Gateway now persists only the resolved, reversible switch actions for the active window and uses those when restoring the baseline. A Gateway integration test covers the selected branch, the persisted state, and restoration after the window ends.

## Remaining capability gaps and information sources

- Shelly starter/condition support now uses scalar values exposed by a fresh Device Engine LAN sample (for example Gen2 `switch:0.output` / `switch:0.apower` and Gen1 `relays:0.ison` / `meters:0.power`). The API advertises only values actually observed in a current sample; stale/offline readings fail closed. Hardware and firmware variation means a device only exposes the fields its local protocol response contains.
- Phone presence, alarms/emergency services, voice routines, cloud scenes, and push notifications require a real provider, credentials/device support, and their own failure/security model. A local history record is not a push notification.
- Additional useful evidence can be retained locally from existing Device Engine snapshots: source, observed time, freshness, evaluation decision, selected branch, command confirmation, and failed step. The current rule run history already keeps bounded per-run outcomes and evaluation details; it should remain the source of truth for explaining why a rule did or did not run.

## Official references

- Home Assistant: [Automation triggers](https://www.home-assistant.io/docs/automation/trigger/), [conditions](https://www.home-assistant.io/docs/automation/condition/), [modes](https://www.home-assistant.io/docs/automation/modes), [testing and traces](https://www.home-assistant.io/docs/automation/testing/).
- SmartThings: [Rules](https://developer.smartthings.com/docs/automations/rules) and [getting started](https://developer.smartthings.com/docs/automations/getting-started-with-automations/).
- Apple: [Use automations in Home](https://support.apple.com/en-gb/guide/iphone/iph6d50ec543/27/ios/27).
- Google: [Supported starters, conditions and actions](https://support.google.com/googlehome/answer/15684394?hl=en-VC).
- Amazon Alexa: [Create a routine](https://digprjsurvey.amazon.com/csad/help/node/G2PYLKJN3XVZ55EQ) and [What routines can do](https://digprjsurvey.amazon.com/csad/help/node/GJWYQVSUF3W9V7N9).
- Tuya: [Scene Linkage](https://developer.tuya.com/en/docs/iot/Scenario-connection-settings?id=Kbr989qepvih9).
