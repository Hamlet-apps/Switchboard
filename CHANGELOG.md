# Changelog

Release Please adds each new release at the top of this file, from the `feat:` and `fix:` commits since the last one.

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
