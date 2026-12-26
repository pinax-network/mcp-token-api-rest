# Pinax MCP Server

An [MCP](https://modelcontextprotocol.io) server that exposes the Pinax API (formerly the Token API) to Claude and other AI assistants. It generates its tools from the API's OpenAPI specification and supports hot-reloading when the API is updated.

The API lists the networks it serves, and how fresh each one is, at https://api.pinax.network/v1/networks.

Pinax hosts this server at `https://mcp.pinax.network`. Clients that only support stdio connect through the bridge client: https://github.com/pinax-network/pinax-mcp

Other useful links:
- Setup guide: https://app.pinax.network/docs/guides/mcp
- API documentation: https://app.pinax.network/docs

## Installation

Install using uv (recommended):

```bash
uv pip install git+https://github.com/pinax-network/mcp-token-api-rest.git
```

Or with pip:

```bash
pip install git+https://github.com/pinax-network/mcp-token-api-rest.git
```

For development, clone the repository and install in editable mode:

```bash
git clone https://github.com/pinax-network/mcp-token-api-rest.git
cd mcp-token-api-rest
uv pip install -e .
```

## Usage

Start the MCP server:

```bash
python -m src.server
```

The server will connect to the Pinax API at `http://localhost:8000` by default and expose its endpoints as MCP tools. You can customize the connection using environment variables:

```bash
export TOKEN_API_BASE_URL=https://api.pinax.network
python -m src.server
```

Once running, the server listens on `http://localhost:8080` and provides tools for querying blockchain data. For example, through Claude you could ask "What's Vitalik's ETH balance on mainnet?" and it would use the appropriate Pinax API endpoints.

The server checks for API updates every 5 minutes (configurable) and hot-reloads the OpenAPI specification without requiring a restart.

## Docker

Build and run with Docker:

```bash
docker build -t mcp-token-api .
docker run -p 8080:8080 -e TOKEN_API_BASE_URL=http://your-token-api:8000 mcp-token-api
```

## Configuration

Configuration is done through environment variables:

- `TOKEN_API_BASE_URL` sets the Pinax API endpoint (default: http://localhost:8000)
- `MCP_HOST` and `MCP_PORT` control where the MCP server listens (default: 0.0.0.0:8080)
- `VERSION_CHECK_INTERVAL` sets how often to check for API updates in seconds (default: 300)
- `MCP_STATELESS_HTTP` serves each request without a server-side session (default: true). Stateful mode keeps every session until the client sends DELETE, so clients that never do leak memory

## Testing

`TOKEN_API_AUTH_TOKEN` provides authentication if required (for tests)

Run the test suite:

```bash
pytest tests/test_server.py -v
```

Skip integration tests that require a running Pinax API:

```bash
pytest tests/test_server.py -v -m "not integration"
```

## License

[Apache-2.0](LICENSE)
