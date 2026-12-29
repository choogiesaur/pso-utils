# pso-utils
A collection of Python utilities made for parsing file formats used in Sega's Phantasy Star Online (PSO) for Nintendo Gamecube. Enables users to unpack archives, optionally modify the extracted assets, and repack them in a format that is accepted by the game's engine. The motivation is to facilitate creating custom content for a beloved cult classic MMO!

These tools were made for the Gamecube version of PSO. Due to small differences in file format, they will likely not work with other versions (and I made them because I found Gamecube utilities to be lacking.)

- GSL - Archive format usually containing 2D textures to be applied to 3D models
- BML - Archive format containing assets for in-game enemies and items, including textures, 3D models, and animations 
- quest_util - Put a download quest onto a GameCube PSO memory card (encrypted to the player's serial), plus helpers to import .gci saves into a card image and to grow a card

Please delve into each tool's folder for specific usage.

There's some edge case behavior I haven't fully figured out yet, so if you encounter a bug please create an issue so I can track it :). (For instance - does .gsl file section always start at 12288 bytes?)

Pull requests on all my PSO work are welcome! :) I would like to complete these tools but don't have time at the moment.

[support me on kofi!](https://ko-fi.com/T6T41O9SO)

Below are backups of reverse-engineered specs of various formats and protocols taken from the now offline Sharnoth PSO Developers wiki, which used to be here: http://sharnoth.com/psodevwiki/

## Networking
[Protocol](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_Networking_Protocol.pdf)

[Messages](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_Networking_Messages.pdf)

[Detailed Message Flow](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_Detailed_Message_Flow.pdf)
## File Formats
[AFS](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_AFS_Format.pdf)

[Quest Meta Data and Object Code (bin)](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_Quest_Meta_Data_(bin).pdf)

[Quest Map Data (dat)](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_Quest_Map_Data_(dat).pdf)

[Ninja (nj)](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_NJ_Format.pdf)

[REL](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_REL_Format.pdf)

[GSL Archive (gsl)](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_GSL_Format.pdf)

[BML Archive](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_BML_Format.pdf)
## Encryption and Compression
[PRS Compression](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_PRS_Compression.pdf)
## Assets
[Client Overview](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_Assets_Client.pdf)

[Server Overview](https://github.com/choogiesaur/pso-utils/blob/main/specs/Sharnoth_Assets_Server.pdf)
