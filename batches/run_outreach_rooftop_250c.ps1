$env:APPLY = "1"  # always push to Salesforce; beats APPLY=0 in .env
$env:IDS = (Get-Content "$PSScriptRoot\ids_outreach_rooftop_250c.txt") -join ","
python -m enrichment
