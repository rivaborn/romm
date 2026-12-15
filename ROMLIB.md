# romlib fork

This branch (`romlib`, from RomM 5.5.2) runs RomM on a ROM library that another service owns: the OwnedGames
ROM repo, laid out as `<console>/<letter>/<game>` on drives that only romlib's API writes to. Everything is
behind `ROMLIB_URL`; without it this is upstream RomM.

| Setting                    | Meaning                                                              |
| -------------------------- | -------------------------------------------------------------------- |
| `ROMLIB_URL`               | romlib's base URL; also allowed through RomM's SSRF guard            |
| `ROMLIB_TOKEN`             | romlib's write token (uploads, metadata export)                      |
| `ROMLIB_LIBRARY_READ_ONLY` | default `true` when `ROMLIB_URL` is set: library writes answer `403` |

| Change                                                        | Files                                                                            |
| ------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| Read-only library handlers, heartbeat `LIBRARY_READ_ONLY`, UI | `handler/filesystem/*`, `exceptions/fs_exceptions.py`, `DeleteRomDialog.vue`     |
| Uploads staged outside the library and sent to romlib         | `handler/rom_upload.py`, `endpoints/roms/upload.py`, `handler/romlib_handler.py` |
| First-scan hashes from `<console>/.meta/hashes.tsv`           | `handler/romlib_hashes.py`, `roms_handler.get_rom_files`                         |
| Hash export beside the drives                                 | `tools/romlib_hash_export.py`                                                    |
| gamelist.xml and media exported into romlib's metadata store  | `utils/romlib_gamelist_exporter.py`                                              |
| Tests                                                         | `tests/handler/test_romlib.py`                                                   |

Deployment notes live in the OwnedGames repo (`romlib/ROMM.md`).
