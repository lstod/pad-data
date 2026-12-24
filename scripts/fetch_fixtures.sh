#!/usr/bin/env bash
# Downloads the source charts that scripts/extract.py reads into fixtures/.
# fixtures/ is gitignored: manufacturer images and PDFs are never committed.
# Local only; CI never runs this.
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p fixtures

UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'

fetch() {
  local out="$1" url="$2"
  if [[ -s "fixtures/$out" ]]; then
    echo "have  fixtures/$out"
    return
  fi
  echo "fetch fixtures/$out <- $url"
  curl -fsSL --retry 3 -A "$UA" -o "fixtures/$out.part" "$url"
  mv "fixtures/$out.part" "fixtures/$out"
}

fetch ebc-racing-2025.pdf \
  'https://www.ebcbrakes.com/wp-content/uploads/2025/02/EBC_RACING_CAT_ISSUE_902_2025_WEB.pdf'
fetch ebc-rpx-chart.jpg \
  'https://www.ebcbrakes.com/wp-content/uploads/2021/06/RP-x-Race-Compound-mu-chart-1-scaled.jpg'
fetch ebc-rp1-chart.jpg \
  'https://www.ebcbrakes.com/wp-content/uploads/2021/06/RP-1-Race-Compound-mu-chart-scaled.jpg'
fetch gieffe-ferodo-2020.pdf \
  'https://www.giefferacing.com/admin/public/allegato/2019/09/17/mescole_pastiglie_2020_ENG_pad_compounds.pdf'
fetch hawk-motorsports-rev3.jpg \
  'https://s3.us-east-1.amazonaws.com/hawkperformance.staging.assets/public/uploads/vehicles/All-Motorsports-Mu-v.-Temp-Rev-3.jpg'
fetch hawk-dtc60-single.jpg \
  'https://s3.us-east-1.amazonaws.com/hawkperformance.staging.assets/public/uploads/spiderGraphs/DTC_60_TEMP_GRAPH.jpg'

# EBC spidergrams (1-10 radar scores), linked from the snapshot product pages.
# Extra Duty's page shows the Elite chart, kept only to confirm its title.
SPIDER='https://www.ebcbrakes.com/wp-content/uploads/2021/06'
mkdir -p fixtures/spider
fetch spider/rp-x.jpg "$SPIDER/Spidergrams_2023_RPX.jpg"
fetch spider/rp-1.jpg "$SPIDER/Spidergrams_2023_RP1.jpg"
fetch spider/redstuff.jpg "$SPIDER/Spidergrams_November_2022_Redstuff.jpg"
fetch spider/greenstuff.jpg "$SPIDER/Spidergrams_November_2022_Green-stuff-1.jpg"
fetch spider/yellowstuff.jpg "$SPIDER/Spidergrams_November_2022_Yellowstuff.jpg"
fetch spider/ultimax2.jpg "$SPIDER/Spidergrams_2023_Ultimax.jpg"
fetch spider/extra-duty-elite.jpg "$SPIDER/Spidergrams_November_2022_Elite.jpg"

if command -v shasum >/dev/null; then
  (cd fixtures && shasum -a 256 ebc-racing-2025.pdf ebc-rpx-chart.jpg ebc-rp1-chart.jpg \
    gieffe-ferodo-2020.pdf hawk-motorsports-rev3.jpg hawk-dtc60-single.jpg spider/*.jpg)
fi
