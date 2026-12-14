$env:IDS = (Get-Content "$PSScriptRoot\ids_outreach_rooftop_250b.txt") -join ","
python -m enrichment
