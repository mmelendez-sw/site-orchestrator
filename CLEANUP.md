# Cleanup manifest — Dec 2026

Tracks structural changes made during the Dec-2026 cleanup pass so that
references in scripts, bookmarks, and muscle-memory can be updated.

## Files moved

| Old path | New path |
|---|---|
| `ids_outreach_verified_250.txt` | `batches/ids_outreach_verified_250.txt` |
| `ids_outreach_verified_250b.txt` | `batches/ids_outreach_verified_250b.txt` |
| `ids_outreach_verified_250c.txt` | `batches/ids_outreach_verified_250c.txt` |
| `ids_rooftop_holdout_phase_b.csv` | `batches/ids_rooftop_holdout_phase_b.csv` |
| `ids_rooftop_holdout_phase_b.txt` | `batches/ids_rooftop_holdout_phase_b.txt` |
| `ids_siteacq_tier2_rooftop_100.txt` | `batches/ids_siteacq_tier2_rooftop_100.txt` |
| `holdout_247.txt` | `batches/holdout_247.txt` |
| `naip_only_43.txt` | `batches/naip_only_43.txt` |
| `run_outreach_verified_250.ps1` | `batches/run_outreach_verified_250.ps1` |
| `run_outreach_verified_250b.ps1` | `batches/run_outreach_verified_250b.ps1` |
| `run_outreach_verified_250c.ps1` | `batches/run_outreach_verified_250c.ps1` |
| `run_phase_b.ps1` | `batches/run_phase_b.ps1` |

No code paths reference these files; they are standalone run scripts with
inline IDs or plain ID lists. No import updates required.
