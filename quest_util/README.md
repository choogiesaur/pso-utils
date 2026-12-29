## quest_util
Tools for putting a download quest onto a GameCube PSO Episode I & II memory card, and for managing the card it lands on. A download quest is stored as a pair of card files (the even index holds the `.bin` script and the quest header, the odd index holds the `.dat` map and enemy layout), and each quest is encrypted with the player's serial number, so a card only loads the quests built for it.

The on-card format and the ciphers were worked out from the GameCube version; the PRS compressor and the V2 quest cipher are implemented here, so no extra dependencies are needed (Pillow is optional, only for `--banner`/`--icon`).

### import_quest.py
Builds a correctly encrypted download-quest save from a quest's `.bin` and `.dat` (or a bundled `.qst`) and either writes the two `.gci` files or adds the quest straight to a card image. Inputs may be PRS-compressed (the usual form) or raw; the tool detects which and compresses raw input.

The quest is keyed to the player's serial. You can pass it directly (`--serial`), read it from a character save or card image (`--serial-from`), or use serial 0 (`--offline`).

```
# From the two quest files to a pair of .gci files, keyed to serial 12345678
python import_quest.py --bin QUEST.bin --dat QUEST.dat --serial 12345678 --gci-dir out/

# From a bundled .qst straight onto a card, reading the serial from the card itself
python import_quest.py --qst QUEST.qst --serial-from card_a.raw --card card_a.raw

# Give it a banner and icon picture, and a custom title in the card manager
python import_quest.py --bin Q.bin --dat Q.dat --offline --card card_a.raw \
    --title "My Quest" --banner banner.png --icon icon.png
```
Run `python import_quest.py -h` for the full set of options (serial sources, card-file index, title, banner/icon, template, language).

Writing to a card (`--card`) calls `import_gci.py` for you, so keep the two scripts side by side.

### import_gci.py
Imports GameCube save files (`.gci`) into a memory card image (the Dolphin `.raw` layout, any size from 4 to 64 Mbit). A file already on the card with the same game code, maker code and file name is replaced. PSO saves are tied to the card they were made on, so on import the card's serial is written into `PSO_SYSTEM` and its CRC recomputed, exactly as Dolphin's card manager does. Without `--out` the card is rewritten in place after a backup.

```
python import_gci.py card_a.raw PSO3_QUEST.gci PSO3_QUEST2.gci
python import_gci.py card_a.raw QUEST.gci --out new_card.raw
```

### resize_card.py
Grows a card image to a larger size while keeping every save, for when a small card runs out of blocks for more quests. Growing only; it refuses to shrink a card. Without `--out` the card is rewritten in place after a backup.

```
python resize_card.py card_a.raw --mbits 16
python resize_card.py card_a.raw --mbits 64 --out big_card.raw
```
