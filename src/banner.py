"""Version and startup banner."""

# The only place the version is written; pyproject.toml reads it from here.
VERSION = "1.0.1"

def jadx_mcp_server_banner() -> str:
    """
    Generate ASCII art banner for server startup.

    Returns:
        str: Multi-line ASCII art banner with project information

    Note:
        Displayed on server startup if terminal supports Unicode characters
    """
    return f"""
                ░█████    ░███    ░███████   ░██    ░██       ░███    ░██████   ░███     ░███   ░██████  ░█████████  
                  ░██    ░██░██   ░██   ░██   ░██  ░██       ░██░██     ░██     ░████   ░████  ░██   ░██ ░██     ░██ 
                  ░██   ░██  ░██  ░██    ░██   ░██░██       ░██  ░██    ░██     ░██░██ ░██░██ ░██        ░██     ░██ 
                  ░██  ░█████████ ░██    ░██    ░███       ░█████████   ░██     ░██ ░████ ░██ ░██        ░█████████  
            ░██   ░██  ░██    ░██ ░██    ░██   ░██░██      ░██    ░██   ░██     ░██  ░██  ░██ ░██        ░██         
            ░██   ░██  ░██    ░██ ░██   ░██   ░██  ░██     ░██    ░██   ░██     ░██       ░██  ░██   ░██ ░██         
             ░██████   ░██    ░██ ░███████   ░██    ░██    ░██    ░██ ░██████   ░██       ░██   ░██████  ░██         
            
            
            
            Author         -> Jafar Pathan (zinja-coder@github)
            For Issues     -> https://github.com/FlyPhantomFly/android-jadx-mcp
            Server Version -> v{VERSION} (based on jadx-mcp-server v6.5.0)
            
          """
