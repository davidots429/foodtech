"""Candidate sizing only; UTC accuracy and trial workload gates are unchanged."""
SAMPLES=24_000
PERIOD_MS=20
ROWS_PER_FRAME=24
MAX_FRAMES=(SAMPLES+ROWS_PER_FRAME-1)//ROWS_PER_FRAME+1
MAX_BODY=8_000_000
