# Changelog

Release Please adds each new release at the top of this file, from the `feat:` and `fix:` commits since the last one.

## [0.5.0](https://github.com/Hamlet-apps/Switchboard/compare/v0.4.0...v0.5.0) (2026-12-21)


### Features

* **builder:** copy and paste steps, within a workflow or into another one ([c775175](https://github.com/Hamlet-apps/Switchboard/commit/c775175635ddba322c77ce8bb9329c62bcd2ca7b))
* **builder:** duplicate a step from its button on the canvas or in its editor ([44dca8f](https://github.com/Hamlet-apps/Switchboard/commit/44dca8f23238ed66ca0f93edf02ef8e285bd1462))
* **builder:** Filter, If and Switch can check whether a value is one of several ([6296573](https://github.com/Hamlet-apps/Switchboard/commit/62965735c7379dc4f37aeebd6f064aacded084b8))
* **builder:** what's inside {{ }} is coloured green when it works and red when it doesn't ([c1c01d5](https://github.com/Hamlet-apps/Switchboard/commit/c1c01d5b9c466872642fa6c035cf3d6e46bf0ff3))

## [0.4.0](https://github.com/Hamlet-apps/Switchboard/compare/v0.3.1...v0.4.0) (2026-12-18)


### ⚠ BREAKING CHANGES

* **deploy:** in production, set DATABASE_URL (Postgres, or sqlite:////path/on/a/lasting/disk.sqlite3 to keep SQLite) and ALLOWED_HOSTS (e.g. switchboard.example.org) before upgrading, or Switchboard won't start. If your proxy doesn't send X-Forwarded-Proto, set HTTPS_REDIRECT=off.

### Features

* **shell:** the sign-in sunset now sits quietly in the corner of every page ([6963940](https://github.com/Hamlet-apps/Switchboard/commit/6963940619bab75161662c5706df458bd00d34d0))


### Bug Fixes

* **deploy:** production needs a lasting database and its host names, sends http to https, and logs server errors ([12e5249](https://github.com/Hamlet-apps/Switchboard/commit/12e5249a247da1995f2a833d98251121c3c53664))
* **sign-in:** sign-in pauses for 15 minutes after 10 wrong passwords for one username ([acb1474](https://github.com/Hamlet-apps/Switchboard/commit/acb1474951c5a3459d7b791f2bb724909d0ebae1))

## [0.3.1](https://github.com/Hamlet-apps/Switchboard/compare/v0.3.0...v0.3.1) (2026-12-18)


### Bug Fixes

* **shell:** the side rail now looks like Pavilion's and Town Hall's ([09a1bcc](https://github.com/Hamlet-apps/Switchboard/commit/09a1bcc77aef0fa865015a1ae8db52fa1ac8db8a))
* **shell:** the side rail now looks like Pavilion's and Town Hall's ([ee3bd3c](https://github.com/Hamlet-apps/Switchboard/commit/ee3bd3c5eb58fb87c0e5118bf225e7e7fe2b6c3a))

## [0.3.0](https://github.com/Hamlet-apps/Switchboard/compare/v0.2.0...v0.3.0) (2026-12-17)


### Features

* **buildings:** Post Office joins the village, with its logo and its place in the protocol ([ea70e4c](https://github.com/Hamlet-apps/Switchboard/commit/ea70e4c819b4bf46d62f008fa849580c1cfd6538))
* **engine:** a step can wait for a person and leave by the choice they made ([d7416f4](https://github.com/Hamlet-apps/Switchboard/commit/d7416f4e07b7618ad76688466fb23bf7ce65376e))
* **engine:** workflows can hold a Telegram conversation through Post Office ([19fba84](https://github.com/Hamlet-apps/Switchboard/commit/19fba843e07ac07791b3160fe0c1cf8b68527651))

## 0.2.0 (2026-12-09)

The first tagged release. Earlier versions were assigned afterwards from the commit history.

### Features

* If and Switch steps; the old condition step is now Filter
* For each: a loop step that runs its steps once per item of a list
* Helper steps, an Error output, and expressions in `{{ }}`
* Wire steps by hand on a free canvas, with real building logos
* Buildings are held to their manifest; dropdowns are filled with what the building really has
* Real-time event listener for testing triggers
* A workflow caught starting itself in a loop is paused

## 0.1.0 (November 22, 2026)

* First build: workflows, the builder, runs, and connecting buildings (Town Hall, Pavilion)
