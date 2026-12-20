# Bambu Lab to Snapmaker U1 Converter

A web-based tool to convert Bambu Lab .3mf projects to Snapmaker U1 format, preserving multi-color painting and filament assignments.

**Live version:** [https://bl2u1.nbn.cat](https://bl2u1.nbn.cat)

## Features

- Converts Bambu Lab/Bambu Studio .3mf files to Snapmaker U1 compatible format
- Preserves color painting and multi-color assignments
- Applies the 0.20mm Standard print profile for U1
- Remaps filament types to U1 compatible profiles
- Automatically enables Tree Supports (auto) if the original model has supports enabled
- Keeps the project palette and checks the four-tool limit on each plate, including assigned parts and painted faces
- Real-time upload progress bar
- Exports one editable U1 .3mf by default, preserving the original plate order and names. A ZIP of separate plates and a filament map is optional.
- Simple drag & drop interface
- No installation required (web-based)

## How It Works

1. Upload your Bambu Lab .3mf file
2. Review each plate's filament list and adjust the U1 materials and colors.
3. For one editable project, click **Convert and Download**. To get one file per nonempty plate and a filament map, select **Export separate plates as a ZIP instead** before converting.
4. Open the result in **Snapmaker Orca**, assign the spools for each plate and slice before printing. The converter discards the original Bambu G-code.

For example, a project can use white, blue, black and gray on the first plate and swap blue for red on the second. Each plate fits the U1's four tools, even though the project has five colors. If a plate needs a fifth filament, edit that plate in the source slicer and upload again.

## Self-Hosting

### Requirements

- Python 3.10+
- Flask

### Optional verification with Snapmaker Orca

The web app runs without a slicer. Some versions of Snapmaker Orca lose colors when a mixed-color plate skips slots in the shared palette. For those layouts, use the ZIP option or configure local verification.

On a trusted local installation, set `BL2U1_ORCA` to the slicer executable before starting the app. On macOS, for example, run

```bash
export BL2U1_ORCA="/Applications/Snapmaker Orca.app/Contents/MacOS/Snapmaker_Orca"
```

This runs an external application on uploaded files. Leave it unset for untrusted uploads. For combined exports, the CLI reopens the project and slices mixed-color plates in a temporary directory. It checks filament use and discards the generated G-code. It never sends a print. Missing plate previews may appear blank after export.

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
5. **Logical palette**: Combined exports can reorder filament slots to group colors used together. Separate exports renumber each plate's slots starting at one. Both pad small palettes to four slots.

API clients should send all filament IDs returned by `/analyze` in the `colors` object to `/convert`. The optional `mode` field accepts `combined` (default) or `separate`. A single nonempty plate always returns a 3MF. The response includes the download name and URL.

Run `python -m unittest discover` from the project root to exercise both export modes without a slicer.

### File Cleanup

Uploaded files are automatically deleted after 8 hours to save disk space.

## Limitations

- Up to 16 project slots and 40 plates. Each plate can use up to four slots, including assigned materials, painted faces and supports.
- Projects need Bambu plate and instance metadata. Nested external components, custom layer commands and layer-range overrides are unsupported.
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

- Snapmaker community for feedback and testing
- Bambu Lab for the excellent .3mf format documentation

## Support

If you find this tool useful, consider [buying me a coffee](https://buymeacoffee.com/josuanbn)!
