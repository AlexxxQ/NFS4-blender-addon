# Need for Speed High Stakes PS1 GEO Import/Export

Compatibility package prepared for Blender 5.1.2. It includes the original GEO importer, exporter, facet-flag panel, icon, and license.

## Install

1. In Blender, open **Edit > Preferences > Add-ons**.
2. Choose **Install from Disk** and select `NFS_HS_PS1_IO_Blender_5.1.2_track_import.zip`.
3. Enable **Need for Speed High Stakes PS1 GEO Import/Export** in the add-on list.

The import and export commands are available from **File > Import** and **File > Export**. Import `.geo` files extracted from the game archives. To load textures automatically, keep the vehicle's companion `.psh` files in the same folder as its `.geo`; the importer decodes the PS1 pages and links images to the material IDs used by the model. The importer also has a **Mirror left/right** option, enabled by default, for GEOs whose steering wheel and driver are on the opposite side.

### PS1 track geometry and static-object import

Use **File > Import > NFS High Stakes PS1 Track (.grp)** and select the base track geometry file, for example `ZTR03.GRP` from the game's `DATA` folder. Keep its matching PSH in the same folder; for night variants such as `ZTR00N.GRP`, the texture file is `ZTR00N0.PSH`. The importer decodes the PSH page into a 4096x768 atlas and maps track and static-object materials to their source shapes.

The default scale is 0.01 and applies consistently to road geometry, static mesh coordinates, and instance positions. **Import Static Objects** is enabled by default and imports the track's shared object definitions and their placements, including chunk props, persistent statics, and midground statics. The objects are grouped into separate collections and use linked meshes for repeated instances. Camera-facing billboards and animated/sign objects are imported in a fixed pose; their in-game camera behavior and animation are not reproduced. Special-condition instance groups are imported into a separate collection when present. Track export is not implemented.

### VIV vehicle workflow

- **File > Import > NFS High Stakes PS1 vehicle archive (.viv)** opens a VIV picker, then a second dialog listing vehicles from every VIV in the selected folder. Choose a vehicle to open its matching archive and import the GEO; duplicate vehicle labels include the archive name. Companion PSH pages are unpacked temporarily and imported as texture atlases. The **Color** setting selects one of the game's 16 palette slots (shown as Color 1–16 because the game data has no names); the first and second groups of eight use the vehicle's L and D palette banks.
- Select the imported vehicle collection and use **File > Export > NFS High Stakes PS1 vehicle archive (.viv)**. The original GEO and PSH supply the game's PS1 graphics. Enable **Export geometry and UVs** to save mesh and UV changes in a separate `.geo.hd` member, which the HD renderer and Blender importer use when available. The exporter embeds assigned 512x512 atlases as HD PNGs. **Include edited 256x256 images in HD mode** also allows edited original-size images and doubles their pixels for the HD atlas.
- The BMW Z3 garage/race car is the standard BMW Z3 car entry, but the game loads `ZZZBMWZH.VIV` for its high-detail model. The `(H variant)` item in the add-on is that same car's high-detail model. Import/export the H variant when changing its texture pages, and install the result as `ZZZBMWZH.VIV`; the base `ZZZBMWZ.VIV` contains different geometry and texture-page mappings.
- Export to a new VIV file. The input archive is not overwritten.

For HD texture replacement, resize or replace the matching PSH atlas image in the material with a 512x512 image before exporting. Keep the material ID and its source PSH association. The add-on stores each upgraded atlas and a material-to-atlas map inside the VIV; the modified port reads those members in both the vehicle selection menu and gameplay. Install the exported VIV in the game's `DATA` folder in place of the same vehicle variant. No loose PNG is needed.

## Compatibility changes

- Added a package entry point so Blender can install and enable the importer and exporter together.
- Set the minimum Blender version to 3.6.0.
- Replaced removed split-normal calculation/free calls with mesh updates while retaining custom-normal import.
- Updated the facet-flag panel to use Blender mesh attributes.
- Updated the viewport framing call for Blender 5 context overrides.
- Added companion SHPP/PSH texture-page decoding and material image links.
- Decoded PS1 alpha from zero-valued CLUT colors, matching transparent VRAM texels.
- Decoded PS1 STP bit 15 as per-pixel 50% alpha.
- Applies PS1 STP alpha only where both the texel and the GEO face enable semi-transparency; this keeps shared roof/window texture pages opaque on roof faces.
- Uses Blender's blended surface method only for material IDs with GEO faces that enable STP transparency.
- Uses dithered rendering with a direct PSH alpha link for vehicle material IDs 4 and 13.
- Added an optional left/right mirror that reverses face winding and UV corners with the geometry.
- Added a VIV import color selector that applies the selected car palette bank and row to indexed vehicle textures.

## Horizon import

Choose **File > Import > NFS HS PS1 Horizon (.BIN)** and select a track BIN such as ZTR03.BIN. Keep the matching PSH page in the same folder and select a sky preset. The importer adds an editable inward-facing sky dome and horizon ring as one mesh, with UVs, packed textures and emission materials. Presets with stars or a moon add separate preview objects under the horizon. Keep ZSFX.PSH alongside the track files to load the original moon texture. The game draws the stars from its preset, and uses the exported moon image when available.

### Export to the port

Select the imported horizon object and use **File > Export > NFS HS PS1 Horizon (.SKY)**. The **Sky preset** defaults to the object's imported preset and updates the filename when changed. Select the game's DATA folder. For ZTR03 the names are ZTR03_0.SKY (clear day), ZTR03_1.SKY (clear night), ZTR03_2.SKY (wet day), and ZTR03_3.SKY (wet night). The selected preset sets the destination for the current mesh. Use the HD renderer to load the custom mesh. The original BIN and PSH files still supply the track settings and stock horizon when no custom file is installed.

The export uses evaluated triangles, the active UV map, Sky tint corner colors, and one Image Texture per material. Images are embedded in the SKY file. The game places the mesh around the viewing camera with the track's axis convention. Procedural node effects are not exported. The NFS horizon layer face attribute selects whether a face renders behind or in front of stars and celestial effects.

To replace the moon, open a new image in the **Image Texture** node of **NFS Moon (Preview)**, then select and export its parent horizon. The updated HD renderer uses the new image at the position and size set by the game. Existing SKY files without a moon image keep the original moon sprite.
