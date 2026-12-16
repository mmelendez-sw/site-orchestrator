$env:IDS = (Get-Content "$PSScriptRoot\ids_outreach_rooftop_250c.txt") -join ","
python -m enrichment
