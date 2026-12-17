lsof -ti:8000,8001,7860 | xargs kill -9
export MCP_SERVERS_FILE=./src/system_tests/e2e/config/mcp_servers.yaml
export E2E_DIGITAL_SALES_OPENAPI_URL="http://localhost:${DYNACONF_SERVER_PORTS__DIGITAL_SALES_API:-8000}/openapi.json"
uv run digital_sales_openapi &
uv run registry