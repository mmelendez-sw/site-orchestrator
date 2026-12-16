$env:IDS = (Get-Content "$PSScriptRoot\ids_outreach_rooftop_57.txt") -join ","
python -m enrichment
