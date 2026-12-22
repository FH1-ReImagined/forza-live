# Reviewing a mod or texture pack before approval

An upload that passes the automatic checks waits in the admin's **Hub items** (state `review`)
until a maintainer approves it ([`README.md`](README.md#what-an-upload-goes-through), step 6). The
checks say that the zip is safe to unpack and holds only allowed file types. They cannot say what
the game does with a changed game file: only loading it tells. This page is the checklist for that
review, about 10 to 15 minutes an item, then the reasons behind it.

## The checklist

Once, before your first review: set up a [review copy](#the-review-copy) of the game.

For each item in **Hub items**:

1. **Read the item's page.** Title, description, version, the manifest (the four fields the
   launcher shows), `files`, `unpacked`, `scanner`, and `names` (the first 500 paths). `scanner`
   is the ClamAV engine and the signatures the upload was scanned with: `ClamAV 1.4.3, daily
   27500 of 2026-12-21 08:12 UTC`. Their date should be at most a few days before the item's
   `updated` time. Items scanned before the signatures were recorded show the engine only.
2. **Look at the uploader.** `uploaded by` is the account id. In **Users**, search for it: is
   it suspended (not active), what do its audit events say? In **Hub items**, search for it
   without the dash: its other uploads, refused ones and reports on live ones.
3. **Download the clean zip** (the item's **Download the clean zip** link). It is the exact file
   that Approve publishes. Check its SHA-256 against the item's `sha256`. Open its files only with
   a text editor or an image viewer, in the [review account](#the-review-copy) if you have one.
4. **Read the text files:** `mod.toml` or `pack.toml`, and every `.txt` and `.md` file.
5. **Sort the item** with [the table below](#what-needs-a-load-test): a texture pack, a mod that
   needs the [short load test](#the-load-test), or a mod that needs the full one.
6. **Texture pack:** look at the textures (all of them for a small pack, at least 20 and the
   largest ones for a big one). Check `pack.toml` for `preload = true` on a big pack. No load test.
7. **Mod:** do the [load test](#the-load-test) in the review copy, offline.
8. **Content and rights:** [content rules](#content-rights-and-the-uploader), the game's own files,
   other games' or paid content.
9. **Decide.** Approve (**Approve: publish on the download host** in the actions); or refuse with
   a [specific reason](#refusing-an-item); or leave it in review and ask the other maintainers
   (anything you are unsure of).

Never: go online with the review copy, run a file from an upload, or approve an item whose clean
zip you have not loaded or looked at.

## What the automatic checks guarantee

Every item in `review` has passed all of these (`hub_check.py`, `hub_worker.py`, the accounts
service's upload route):

- A zip with stored or deflated entries only: no encryption, no links, devices or other special
  files.
- Paths that stay inside the item's folder; names in plain printable ASCII, at most 255 bytes,
  none that differ only in case, no Windows device names.
- Sizes: the upload at most 512 MB (`FORZA_HUB_MAX_MB`, by default), at most 4 GB unpacked,
  1 GB in one file and 20,000 entries, and the zip bomb ratios, every byte counted.
- Only the allowed types. A mod: `mod.toml`, `.txt` and `.md` beside `media/`, and under `media/`
  only the game's own types (`GAME_TYPES`, [below](#what-needs-a-load-test)). A pack:
  `<16 hex digits>.dds` or `.png` textures, `pack.toml`, and `.txt`, `.md` and `.toml` files.
- No archive, program or script, by name or by the file's first bytes.
- A pack's textures have headers the game reads; a mod's `.dds` and `.png` files start like
  images.
- Every `mod.toml` and `pack.toml` is UTF-8 TOML of at most 64 KB, and the four fields the
  launcher shows have no markup, no character reference and no hidden character.
- ClamAV found nothing, with the signatures the updater fetches, whose `daily` database was at
  most 3 days old (`FORZA_HUB_SIGNATURES_MAX_DAYS`, by default) when the scan started. With no
  signatures, no readable `daily`, or an older one, the worker scans nothing: the uploads wait as
  `queued`.
- The clean zip holds only the checked files, in one folder named after the item; approval checks
  its SHA-256 again before it copies it.

What they do **not** check:

- **What a game file holds.** Any bytes pass under an allowed type: a `.xml`, `.slt` or `.carbin`
  is never parsed. Beyond the test of its first bytes for programs and archives, only a `.dds` or
  `.png` file is checked to be an image.
- **Whether a file is the game's own**, unchanged. The server has no copy of the game to compare.
- **Whether the mod loads**, which build of the game it needs, and the game's own limits: the hub
  takes a file of up to 1 GB, the game's archive at most 64 MB a file (a bigger one may only
  replace a loose file of the game). The launcher's **Add mod…** refuses such a mod.
- **Pictures and words.** The screening worker (`screening/`) does not look at hub items, and the
  text check refuses markup and hidden characters, not words.
- **Rights.** "This is my own work" is a tick the uploader gives.
- **A second container.** The worker that checks the upload also writes the clean zip; a second
  check in another container (#93) does not exist yet.

## What needs a load test

A **texture pack** never reaches the game. The renderer recognises a texture by its fingerprint
and draws the pack's file in its place, on the graphics card only; the game keeps its own copy, and
nothing changes in the save, the physics or what other players see (the game repository's
[`docs/texture_packs.md`](https://github.com/FH1-ReImagined/ForzaHorizon1-ReImagined/blob/main/docs/texture_packs.md)).
The check reads each texture's header the way the renderer does. The worst a pack can do: show a
picture that breaks the rules in place of a game texture, make something see-through (foliage, a
fence; collisions stay), or take graphics memory (replacements stay within
`texture_replace_memory_limit_mb`; a pack with `preload = true` is read whole at start and stays
in graphics memory, which suits a small pack like the decal pack, not a big one). So a pack is
listed after you **look at its pictures**, without a load test.

A **mod** is laid over the game's own archives at start, and the game reads its files as its own
([`docs/modding.md`](https://github.com/FH1-ReImagined/ForzaHorizon1-ReImagined/blob/main/docs/modding.md)).
The game's readers were written for the game's files, not for hostile ones. Judge a mod by the
folders under `media/` it touches first, by its file types second: the same type means different
things in different folders. Where the game keeps each type (its own archives and the title
update):

| Folder under `media/`, types | What the game does with it | The worst a bad file does | Test |
|---|---|---|---|
| `stringtables/<language>/` `.str`; `.txt` beside car and UI files; `ui/fonts/` `.dt`, `.ini` | the text of menus, cars and events; fonts | offensive or misleading text in menus; missing text; a crash on one screen | short |
| `ui/scenes/` `.bgf`, `.bsg`, `.fbf` | menu scenes; the menus run Lua behaviours (`Behaviors/UI4/EventFire.lua` in the disc's `UI.zip`) set up by attributes stored in the scenes | a menu that does not open or closes the game (a soft lock if it is the pause menu or the career); a button that fires another game event (what a changed scene can trigger is not known) | full |
| `.dds`, `.jpg`, `.tga`, `.xds` (`ui/textures/`, the map in `ui/new map/`, `dynamicpost/colourgradingmaps/`, car textures) | read by the game itself, not through the texture pack path. The game's own files (its archives, loose files and the title update; DLC not checked) hold no `.png`: a mod's `.png` is added, and nothing asks for it | an offensive picture; a crash on a damaged file | short, and look at them |
| `audio/`, `tracks/colorado/` `.fsb`, `.fev`, `.soundscape`, `.xml` | sound banks and their settings | silence, noise, a crash | short, and listen |
| `camera/*.ini`, `controllerffb.ini`, `controllerrumble.xml` | cameras, force feedback, rumble | an unusable camera or wheel; a crash | short |
| `physics/` (`PhysicsSettings.ini`, `PI.xml`, `surfaceTypes.xml`, `CollObjects.xml`, `SecondaryTypes.xml`; Title Update 4 has its own `surfacetypes.xml`), `gametunablesettings/` (`GameTunableSettings.ini`, `AIRacing.xml`, `Fame.xml`, `OnlineFame.xml`, `OnlinePrizeTombola.xml`, `WristbandLevels.xml`, `PostRaceOptions/`) | how every car drives and grips, its PI, the opponents, fame, rewards and wristbands | every car drives differently, and those results rank as stock; changed rewards and progress in the save | full |
| `db/gamedb.slt` (SQLite) | cars, parts, prices, the career's data | cars and parts that drive differently and go into the save; a career that does not load; results that rank against the stock game | full |
| `cars/<car>/`, `cars/shared/`, `cars/driver/`, `wheels/` `.carbin`, `.xds`, `.tga`, `.gr2`, `.skinbin`, `.fmbin`, `.xpr`, `.bgf`, `.bsg`, `.fbf`, `.txt` | car models, materials, damage, the driver, animations | a crash when the car loads (garage, autoshow, a race with it in the field); an offensive model; for other players, a placeholder car | full |
| `livery/vinyls/`, `livery/decals/` `.carbin` | the Paint Shop's vinyls and decals | an offensive shape; the Paint Shop does not open | full |
| `gamemodes/`, `aiopenworld/` `.xml`, `.owt` | events, their rules and rewards, the routes of the computer's drivers | an event that cannot be finished, changed rewards, opponents that do not drive | full |
| `tracks/colorado/` `.pgeo`, `.pvsz`, `.fiz`, `.bin`, `.bix`, `.bundle`; `spectators/` `.skinbin`, `.bin` | the world's models, textures, streamed zones and collision, the crowds | a crash or a hang where the zone loads; driving through walls or falling through the world | full, drive there |
| `shaders/`, `tracks/colorado/` `.fxobj` | the game's compiled shaders | broken pictures, a crash, a hung graphics card | full |
| `profileschema/forzaprofile.sch` | the profile's settings and their defaults (the controller deadzones, for one) | a profile the game reads differently with and without the mod (not tried) | full; ask before approving |

A folder the table does not name gets the full test. Not named today: `brakes/`, `carlights/`,
`carchallenges/`, `effects/`, `renderscenarios/`, `realtimesky/`, `animatedobjects/`,
`navigation/`, `speech/`, `camera/*.xml`, and the loose files at the top of `media/`
(`zipmanifest.xml`, `FilesToCache.xml`, `DemoConfigs.xml`, `ThumbnailCamSettings.xml`,
`UICarTargetCameraPresets.xml`).

Online, nothing checks a player's mods ([`docs/modding.md`](https://github.com/FH1-ReImagined/ForzaHorizon1-ReImagined/blob/main/docs/modding.md#restrictions)):

- A mod with files under `media/db/`, `media/cars/` or `media/wheels/` is named to the other
  players of a session in a chat notice (its `mod.toml` name, else its folder; only ASCII
  letters, digits, spaces and `. _ - ( )` are kept, up to 32), and its cars are plain
  placeholders for players without it. That name is shown to strangers: it must fit the content
  rules.
- The server is never told which mods from the mods folder a player has. The game sends no
  `X-Forza-Mods` today; the game's pull request that adds it
  ([ForzaHorizon1-ReImagined#929](https://github.com/FH1-ReImagined/ForzaHorizon1-ReImagined/pull/929),
  open) names only the launcher's own drag tires, and `scores.UNRANKED_MODS`
  (`forza_live/competition/scores.py`) holds only `drag-tires` and the `<unreadable>` marker. So
  every result driven with a hub mod ranks as a stock one. A mod that changes how cars perform is
  listed all the same, after the full load test. Its description must say plainly that it changes
  how cars drive; if it does not, refuse it with that reason ([refusing an item](#refusing-an-item))
  and the uploader can add it and upload again.

## The review copy

A copy of the game that a test cannot harm, set up once.

**Where possible, a separate user account on the PC (or a virtual machine) for reviews.** The
game in the review copy reads files that its readers were never meant to face, and so does your
image viewer (the hub checks only that a mod's `.dds` and `.png` files start like images, and
nothing of its `.jpg`, `.tga` or `.xds` files beyond the test for programs and archives). Both
run as the user who starts them, who can read `live_identity.txt`: your driver's XUID, gamertag
and signing key. That file is in the user's `Documents\forza\4D5309C9` (Windows) or
`~/.local/share/forza/4D5309C9` (Linux), one for every launcher copy of that user except the
Flatpak, which has its own. Another user account has its
own identity, so going online there by mistake does not play as you. There, install the launcher
as new: **Setup** with your game files and Title Update 4, **Build**; the career is a new one.

**Otherwise, a second copy of the launcher with a data folder of its own** (the game repository's
[`docs/launcher.md`](https://github.com/FH1-ReImagined/ForzaHorizon1-ReImagined/blob/main/docs/launcher.md#one-data-folder-portable-mode-786),
"One data folder"):

1. Make it: on Windows, unpack the release's portable zip
   (`ForzaHorizon1-ReImagined-<version>-Windows-x64.zip`) into a folder of its own; it keeps
   everything in `recompdata` beside it. On Linux (or Windows), start the launcher with
   `--data <an empty folder>`.
2. Its first start copies, once, your saves, save backups, settings, Title Update 4, the DLC and
   the extracted game; it copies no mods, texture packs or radio files and changes nothing in your
   usual folders. The game is built again in it (**Setup**, **Build**). Where the drive allows,
   its `game` folder is hard links to your own extracted game: changing a file in one changes it
   in the other. Change nothing in it by hand, only through **Add mod…**.
3. The online identity is your own here (above): a review copy that goes online plays as you,
   puts the mod's results on the boards and shows its name to other players.

In either:

1. **Online > Servers:** select **Offline** and press **Use this server**. A second copy took its
   settings from your usual one, so check it: the **Play** page must say Offline.
2. **Library > Saves:** **Create backup**, named for example "before reviews". **Back up before
   Play** stays on.
3. Update it with every release, so you test what players have.

The review copy is the Title Update 4 build, as most players' is. A file taken from the title
update may not suit the base game ([`docs/modding.md`](https://github.com/FH1-ReImagined/ForzaHorizon1-ReImagined/blob/main/docs/modding.md#restrictions)):
a mod whose log shows `in place of the title update's copy` is for Title Update 4. Its
description should say so; otherwise it gets a test on a copy built without the title update
before approval.

## The load test

In the review copy, with no other mod or pack ticked. The **full test** is every step below. The
**short test** leaves out, in step 3, the race, the garage and the Paint Shop, and step 6: it is
the start, loading the career, every screen, sound or picture the mod changes (until the log
shows `the game reads` for its files), the pause menu, the log and a look.

1. **Mods > Mods: Add mod…**, **Zip file…**, the clean zip (players download it from the item's
   page and do the same; the launcher has no hub download yet,
   [ForzaHorizon1-ReImagined#1167](https://github.com/FH1-ReImagined/ForzaHorizon1-ReImagined/issues/1167)).
   It should say `Added <name> (<n> file(s)).` A `Not added: This mod would not load: ...` is a
   refusal, and a gap in the hub's checks: open an issue here.
2. **Play.** The **Play** page says Offline.
3. **In the game, about 10 minutes:** the title screen and loading the career; 3 minutes of free
   roam where the mod's files are used (its car, its area, its event); one race; the garage and
   the Paint Shop if it touches cars or liveries; the pause menu. Then close the game window (with
   **Settings > Advanced > Native pause menu (experimental)** on, the pause menu's **Quit** in
   offline free roam also offers **Quit to desktop**, which waits for the save). Keep **Stop**
   for a hung game: on Windows it asks the game to close and ends it 10 seconds later, even in
   the middle of a save.
4. **The log:** **Play > Open log folder**, `forza.log`.
   - `Mods: <name>: <n> file(s)`: it loaded. `Mods: skipped <mod>: <why>`, `Mods: not loaded:
     ...`, `Mods: cannot open ...`: refuse. `Mods: <mod>: left out ...`: a file the game does not
     use; find out which and why.
   - `Mods: media/<path> from <mod>: in place of the title update's copy`, `added (over any copy
     in the game's other archives)` or `over 64 MB, not in the archive` (it replaces a loose file):
     what it replaces. Compare with what the description says.
   - `Mods: the game reads media/<path> (<name>)`: the game used that file. A file without this
     line was not tested: get to where the game uses it, or say so in your decision.
   - A crash: the **Play** page shows `The game stopped (exit code N).` with `Last errors in the
     log`, and offers **Review crash report…**. Refuse.
5. **Look and listen:** does it do what its description says, and nothing that breaks the rules?
6. **Remove it:** **Mods > Mods**, select it, **Remove**. Play again, load the career, open the
   garage, close. A car or database mod leaves lines like `Car 1398: its Drivetrain part ... is not
   in the game's database: loaded with the stock part ... instead`: that is the game coping, not a
   failure. A career that no longer loads is a refusal ("it breaks saves").
7. **Library > Saves:** select "before reviews", **Restore selected**, so the next test starts
   from the same career.

For a texture pack, if you want to see it in the game: **Mods > Texture packs**, **Use texture
packs** on, **Add pack…**, **Zip file…**, tick only it. It needs the Vulkan renderer. The log
names what it cannot use (`Texture packs: <fingerprint> not used: <why>`), and says once when
the replacements fill their graphics memory. With your own dump in the review copy (**Dump
textures**), **Add pack…** also notes files that are the game's own textures unchanged.

**If a program, script or archive slipped through** (a file that is not what its type says): do
not open or run it, and do not approve. Tell the other maintainers directly, not in a public
issue with the file. If the item is live, hide it at once (**Hide (stop downloads until it is
shown again)**). The gap gets a fix in `hub_check.py` with a test in `test_hub.py`; then refuse
or take the item down.

## Content, rights and the uploader

- **The hub's rules** are on its page (`mods.html` in the
  [website repository](https://github.com/FH1-ReImagined/website), "Rules"): only the uploader's
  own work, never the game's original files, nothing they may not share. For pictures, models and
  text use the lines the community photos and designs are held to (what the screening worker holds
  and hides, [`screening/README.md`](../screening/README.md#decision-table)): no nudity or sexual
  content, no hate symbols or slurs, no gore. That covers the item's title and description, the
  manifest, every picture and model in it, and what it changes in the game's text.
- **The game's own files:** a mod should hold only the files it changes. A whole car folder, a
  `gamedb.slt` with no change, many files of one archive copied over: ask what changed, or refuse.
  To compare one file with the game's, extract the original with the game repository's
  `tools/unzip21.py ARCHIVE MEMBER OUTDIR` and compare their SHA-256. Most members are
  compressed, and for those it needs `tools/unxmem`, which is not in the repository: build it
  first from `tools/unxmem.c` with the SDK's libmspack (the command is at the top of that file).
- **Other people's work:** models, sounds or textures from other games, paid mods, and other
  authors' mods shared without their permission are refused. That includes what the launcher's
  **Import FM4 cars…** and **Import FM4 tracks…** make from a player's own Forza Motorsport 4
  discs: Forza Motorsport 4's content, for that player only (the FM4 cars mod also carries a whole
  copy of the player's `gamedb.slt`). A read-me that credits someone else is a reason to ask.
- **The uploader:** a suspended account, earlier refusals for content or for the game's files, or
  reports on their live items: look harder, and ask the other maintainers before approving.

## Refusing an item

The admin's **Refuse** shows the uploader "It was refused: a maintainer did not approve it.". To
give the reason, refuse from the accounts service's command line instead:

    python manage.py hub refuse <id> --why "<text>"

The uploader sees `It was refused: <text>.` under "Your uploads" on the hub page (`mods.html`;
the text at most 250 characters, the final full stop added). They can fix it and upload it again
as a new item. Texts to adapt, the parts in brackets made specific:

- **Crash:** `the game closed when it loaded the mod ([in free roam near X / when the car loaded]), with nothing else installed. Add it to your own game with Add mod, check the Mods: lines in forza.log, and upload a fixed version`
- **Files it should not replace:** `it holds game files it does not change ([media/db/gamedb.slt, unchanged]). Keep only the files you changed, then upload it again`. For a file that does harm: `it replaces [media/...], which [breaks the career when the mod is removed / ...]. Leave that file out and upload it again`
- **Content rules:** `[its title / a picture in it / the text it puts in the game] breaks the hub's rules ([what]). Change it and upload it again`. For someone else's work: `it holds work that is not yours ([a model from another game / a paid mod]). Share only your own work`
- **Newer game version:** `it needs a ReImagined version that is not released yet ([what it needs]). Upload it again once that version is out`

## Possible later: a switch per file type

Issue #94 suggests a switch in the admin, so that a type is listed only once somebody has
loaded one in the game. Today the allowed types are a fixed list in `hub_check.py`
(`GAME_TYPES`), the same for every item and applied by the worker. The admin has nothing per
type, approval is per item, and nothing stops **Approve** on an item with a type nobody has
loaded. The worker reports the first 500 paths, not every file's type.

It would need:

- the worker's result to give every type, or better every folder, in the item with its count,
  not only the first 500 names: the same type means different things in different folders;
- a list of the cleared types or folders, kept by the accounts service with who cleared each and
  when, and changed in the admin;
- **Approve** to stop, or ask, when an item holds one that is not cleared;
- tests. The worker stays as it is (no network, nothing read from the admin): the check belongs
  at approval.
