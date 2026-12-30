set -euo pipefail
npm install --no-audit --no-fund --package-lock=false
npm run build
