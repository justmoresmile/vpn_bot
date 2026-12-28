# JustVPN: карта проекта

- `D:/Just_vpn_free_and_prem` — checkout `justmoresmile/vpn_bot`, FastAPI, SQLite, Telegram-бот и Telegram Mini App. OpenAPI в корне.
- `D:/JustVPN_Mobile` — существующий Flutter-клиент. Вход `lib/main.dart`, API `lib/core/network`, VPN `lib/features/vpn`. Android использует Xray, iOS и Windows подготовлены под sing-box. macOS требует отдельного runner и VPN-расширения.
- Premium использует действующие кошельки, подписки и бонусы. Free добавляется отдельными таблицами в той же SQLite и использует общий ID пользователя.
- Начисление Free подтверждается AdMob SSV. Клиентский callback SDK не начисляет время. AdMob и отдельная FREE-группа Remnawave разворачиваются сначала в тестовой среде.

## Free: implemented locally

- `/api/v1/free/status`, `/reward-session`, `/rewards`, `/link`, and `/admob/ssv` are in OpenAPI. Existing routes keep their contracts.
- One verified event adds up to 60 minutes, with at most 3 grants per UTC day and 3 hours remaining. AdMob unit IDs are allowlisted. Nonces expire after 15 minutes. SQLite commits the expiry, history and replay protection together.
- Free profile retrieval provisions a separate `FREE_USERS_<id>` Remnawave identity on demand, scoped to one explicitly configured Free squad and one device. Remnawave enforces the expiration. Retries reconcile by username. Premium users or existing groups are not changed. Test actual response shapes and expiry enforcement against the installed staging panel before rollout.
- Android uses the existing Flutter UI, API and Xray. Free/Premium on the main screen; reward credits come only from server status. The default SDK App ID and rewarded unit are Google test IDs. The SDK's callback alone is never a credit. For actual SSV integration use a staging ad unit configured with the callback and a designated test device. Public Google sample IDs do not configure callbacks for your project.
- On staging set `FREE_REMNAWAVE_API_URL`, `FREE_REMNAWAVE_API_TOKEN`, `FREE_REMNAWAVE_SQUAD_UUID`, `FREE_ADMOB_SSV_AD_UNITS`. Configure HTTPS callback `/api/v1/free/admob/ssv`. Keep disabled on production until verified. Do not log raw SSV query strings or subscription links. The Flutter build accepts `--dart-define=JUSTVPN_ADMOB_REWARDED_UNIT=…` and Android Gradle property `justVpnAdMobAppId` for the configured staging application.
- Next: staging callback end-to-end, profile expiry/renewal on real Remnawave, Android Free + Premium smoke test with staging, then plan Xray-compatible iOS/macOS tunneling. Windows/macOS consume existing confirmed server access without ad grants.
- Focused local tests: `python scripts/test_free_access.py`. Generate the Free OpenAPI fragment: `python scripts/update_free_openapi.py`.

### Production audit, read-only

- Installed panel is Remnawave 3.4.4. Its bundled OpenAPI confirms GET by username, POST/PATCH users, numeric user id, and activeInternalSquads containing objects with uuid and name. The local Free adapter uses that contract.
- Production has one internal squad, Default, which matches the existing Premium setting. It has one VLESS Reality inbound shared by both online nodes. Creating a new squad from that inbound alone would still grant both nodes. Test Free with its own inbound on an isolated panel or node before planning production rollout.
- No production changes were applied. End-to-end provisioning and SSV still require a test environment.
- Live smoke test on Remnawave 3.4.4: with explicit approval, created one temporary Free squad and one user against the existing shared inbound, with a short TTL. Both VLESS Reality endpoints returned HTTP 200 using official Xray. After expiration, the adapter refused the link, Remnawave reported expired access, and both fresh requests using the saved profile returned no HTTP response. Verified deletion of the temporary user and group, and that the list of existing groups remained unchanged. AdMob live SSV is a separate pending test.
