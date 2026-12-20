# Bambu Lab to Snapmaker U1 Converter

A web-based tool to convert Bambu Lab .3mf projects to Snapmaker U1 format, preserving multi-color painting and filament assignments.

**Live version:** [https://bl2u1.nbn.cat](https://bl2u1.nbn.cat)

## Features

- Converts Bambu Lab/Bambu Studio .3mf files to Snapmaker U1 compatible format
- Preserves color painting and multi-color assignments
- Starts from the U1 0.20 mm Standard profile and retains compatible layer heights for projects with scheduled tool changes or variable heights
- Remaps filament types to U1 compatible profiles
- Applies U1 tree support settings when the original project enables supports
- Checks the four-tool limit per plate, counting assigned parts, painted faces, supports and scheduled tool changes
- Real-time upload progress bar
- Exports an editable U1 .3mf or a ZIP of separate plates with a filament map
- Simple drag & drop interface
- No installation required (web-based)

## How It Works

1. Upload your Bambu Lab .3mf file
2. Review each plate's filament list and adjust the U1 materials and colors.
3. Click **Convert and Download** for one editable 3MF with the original plate names and filament order. For one project per nonempty plate and a filament map, check **Export separate plates as a ZIP** before converting.
4. Open the result in **Snapmaker Orca**, assign the spools for each plate and slice before printing. The converter discards the original Bambu G-code.

Downloads keep the original filename and add `-U1` before the extension. For example, `My Kit.3mf` becomes `My Kit-U1.3mf` or `My Kit-U1.zip`. The converter positions each group relative to its plate center, keeping part spacing, orientation and scale when the bed size changes.

For example, a project can use white, blue, black and gray on the first plate and swap blue for red on the second. Each plate fits the U1's four tools, even though the project has five colors. If a plate needs a fifth filament, edit that plate in the source slicer and upload again.

The [Enterprise-D profile in issue #6](https://github.com/josuanbn/bl2u1/issues/6) uses six project colors. All 11 plates sliced with the expected colors in one editable project in Snapmaker Orca 2.4.2. Choose the spools for each plate in the print dialog. For example, plate 3 uses the dark gray and red in project slots 5 and 6.

## Self-Hosting

### Requirements

- Python 3.10+
- Flask

### Optional verification with Snapmaker Orca

Both export modes work without a local slicer. You can also have Snapmaker Orca check combined projects before download.

On a trusted local installation, set `BL2U1_ORCA` to the slicer executable before starting the app. On macOS, for example, run

```bash
export BL2U1_ORCA="/Applications/Snapmaker Orca.app/Contents/MacOS/Snapmaker_Orca"
```

This runs an external application on uploaded files. Leave it unset for untrusted uploads. For combined multi-plate exports, the CLI reopens the project, checks the layer and prime tower settings and slices mixed-color plates in a temporary directory.

BL2U1 checks the tool commands in each test slice. If Orca generates a prime tower but selects fewer than two distinct tools, BL2U1 stops the export and identifies the plate, even if Orca reports success. It also checks filament use and scheduled switches. BL2U1 discards the generated G-code and never sends a print. Missing plate previews may appear blank after export.

### Installation

```bash
# Clone the repository
git clone https://github.com/josuanbn/bl2u1.git
cd bl2u1

# Install dependencies
pip install flask

# Run the application
python app.py
```

The application will be available at `http://localhost:8080`

### Project Structure

```
bl2u1/
├── app.py                    # Flask backend
├── plates.py                 # Plate analysis and export
├── orca_verify.py            # Optional local verification
├── templates/
│   └── index.html            # Frontend interface
├── uploads/                  # Temporary file storage (auto-cleaned)
├── u1_template.3mf           # U1 template without supports
├── u1_template_supports.3mf  # U1 template with tree supports
└── filament_types.3mf        # Available filament profiles
```

### Template Files

The converter requires template .3mf files configured for Snapmaker U1:

- `u1_template.3mf` - Base template with 0.20mm Standard profile, supports disabled
- `u1_template_supports.3mf` - Same as above but with Tree Supports (auto) enabled
- `filament_types.3mf` - Reference file containing available U1 filament profiles

## Technical Details

The converter performs the following transformations:

1. **Printer Profile**: Changes printer settings from Bambu Lab to Snapmaker U1
2. **Filament Mapping**: Remaps filament types to U1 compatible profiles
3. **Color Preservation**: Maintains all color painting data from the original file
4. **Support Detection**: Uses the project's support setting and preserves object-level overrides.
5. **Logical palette**: Combined exports preserve the source slot numbers and face paint. Separate exports renumber each plate's slots starting at one. Both pad small palettes to four slots.

Snapmaker Orca 2.4.2 can silently skip tool changes when the prime tower has only a single default adhesion category and a plate uses other slots. The converter writes one `filament_adhesiveness_category` value per project slot, including padding. It uses the material profile when available and the [Snapmaker U1 preset categories](https://github.com/Snapmaker/snapmaker-profiles/tree/655b5b7f1711d1aa64d5fd00e061ba76514b0e4c/Snapmaker/filament) for the bundled materials.

The converter rebuilds supported layer switches from their heights and remapped slots. It assigns variable-height profiles to explicit object IDs before splitting. For these projects it also retains compatible wall counts, sparse infill percentages and manual tree supports.

API clients should send all filament IDs returned by `/analyze` in the `colors` object to `/convert`. Each plate's `changes` list contains pairs of height in millimeters and source slot. Pass `recommended_mode` as `mode` to follow the web app's selection. The API accepts `combined` (default) or `separate`. A single nonempty plate always returns a 3MF. Both endpoints report omitted object IDs in `skipped_duplicates`. The conversion response includes the download name and URL.

Run `python -m unittest discover` from the project root to exercise both export modes without a slicer.

### File Cleanup

Uploaded files are automatically deleted after 8 hours to save disk space.

## Limitations

- Up to 16 project slots and 40 plates. Each plate can use up to four slots, including assigned materials, painted faces and supports.
- Projects need Bambu plate and instance metadata. The converter reports and omits an unassigned object only when it can verify a matching copy on a plate and the entire duplicate lies outside all declared plates. Other unassigned objects block conversion.
- Only Bambu `MultiAsSingle` tool changes on distinct printable layers are supported. Other custom layer commands, layer-range overrides, and variable heights on the same plate as scheduled switches are unsupported.
- Nested external components are unsupported.
- Check placement in the slicer, especially when moving from a larger print bed.
- The converted file must be sliced in Snapmaker Orca before printing
- Some advanced Bambu-specific features may not transfer

## Contributing

Contributions are welcome! Feel free to:

- Report bugs
- Suggest features
- Submit pull requests

## License

MIT License - feel free to use, modify, and distribute.

## Acknowledgments

- Thanks to [Alan (@alandebortolo)](https://github.com/alandebortolo) for sharing the [prime tower check in u1-dryrun](https://github.com/DesignMaster-Solutions/u1-dryrun/blob/main/tools/dropped_toolchanges.py) in [Snapmaker Orca issue #1124](https://github.com/Snapmaker/OrcaSlicer/issues/1124#issuecomment-7892056685). It inspired BL2U1's independent check for dropped tool changes.
- Snapmaker community for feedback and testing
- Bambu Lab for the excellent .3mf format documentation

## Support

If you find this tool useful, consider [buying me a coffee](https://buymeacoffee.com/josuanbn)!
