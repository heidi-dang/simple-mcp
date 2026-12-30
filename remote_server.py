#!/usr/bin/env python3
"""Dedicated authenticated, workspace-scoped remote developer MCP endpoint."""
from __future__ import annotations

import time
from typing import Any

import github_oauth
import remote_dev
import security
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

VERSION = '1.4.0-dev'
security.ensure_state_dirs()
CFG = security.load_config()
loaded = github_oauth.load_github_oauth(
    security.CONFIG_PATH.parent / "remote-auth.json",
    security.STATE / "remote-oauth.json",
)
if loaded is None:
    raise SystemExit('Remote developer MCP requires configured GitHub OAuth (remote-auth.json)')
settings, provider = loaded
# Fail closed if the operator has not selected one or more explicit project roots.
remote_dev.roots(CFG) or (_ for _ in ()).throw(SystemExit('Configure remote_dev_roots before starting remote MCP'))

server = MCPServer('simple-mcp-remote-developer',
    instructions=('Actual development tools: create and edit source files, install dependencies, '
                  'run builds, lint and tests, troubleshoot errors and operate Git within an '
                  'approved workspace. These tools apply changes directly, not as proposals. '
                  'Specify the exact workspace from list_workspaces. No privileged host administration.'),
    version=VERSION, auth=settings, auth_server_provider=provider)

@server.custom_route('/healthz', methods=['GET'])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({'ok': True, 'service': 'simple-mcp-remote-developer',
                         'auth': 'github_oauth', 'version': VERSION})

@server.custom_route('/auth/github/callback', methods=['GET'])
async def callback(request: Request):
    return await provider.handle_callback(request)


def call(name: str, args: dict[str, Any], fn):
    t0=time.monotonic()
    try:
        result=fn()
        security.audit('remote_'+name, {k: (v[:160] if isinstance(v,str) else v) for k,v in args.items()}, 'allow',
                       'ok' if result.get('ok') else 'error', '', int((time.monotonic()-t0)*1000))
        return result
    except Exception as exc:
        security.audit('remote_'+name, {k: (v[:160] if isinstance(v,str) else v) for k,v in args.items()}, 'deny',
                       'error', type(exc).__name__, int((time.monotonic()-t0)*1000))
        return {'ok': False, 'error': str(exc)}

@server.tool(title='List authorized workspaces', annotations=ToolAnnotations(readOnlyHint=True))
def list_workspaces() -> dict[str, Any]:
    return call('list_workspaces', {}, lambda: {'ok': True, 'workspaces': [str(r) for r in remote_dev.roots(CFG)]})

@server.tool(title='List source files', annotations=ToolAnnotations(readOnlyHint=True))
def list_files(workspace: str, directory: str = '.') -> dict[str, Any]:
    return call('list_files', {'workspace':workspace,'directory':directory},
                lambda: remote_dev.list_files(CFG,workspace,directory))

@server.tool(title='Read source file', annotations=ToolAnnotations(readOnlyHint=True))
def read_file(workspace: str, path: str) -> dict[str, Any]:
    return call('read_file', {'workspace':workspace,'path':path},lambda: remote_dev.read_file(CFG,workspace,path))

@server.tool(title='Create or overwrite source file', annotations=ToolAnnotations(readOnlyHint=False))
def write_file(workspace: str, path: str, content: str, expected_sha256: str | None = None) -> dict[str, Any]:
    return call('write_file', {'workspace':workspace,'path':path,'content_length':len(content)},
                lambda:remote_dev.write_file(CFG,workspace,path,content,expected_sha256))

@server.tool(title='Edit source file directly', annotations=ToolAnnotations(readOnlyHint=False))
def edit_file(workspace: str, path: str, old_text: str, new_text: str, expected_sha256: str | None = None) -> dict[str, Any]:
    return call('edit_file', {'workspace':workspace,'path':path},
                lambda:remote_dev.edit_file(CFG,workspace,path,old_text,new_text,expected_sha256))

@server.tool(title='Create project directory', annotations=ToolAnnotations(readOnlyHint=False))
def make_directory(workspace: str, path: str) -> dict[str, Any]:
    return call('make_directory', {'workspace':workspace,'path':path},
                lambda:remote_dev.make_directory(CFG,workspace,path))

@server.tool(title='Execute development command', description='Run a build, dependency installer, linter, test, project CLI or debugger command in an authorized project. The command actually executes.', annotations=ToolAnnotations(readOnlyHint=False,openWorldHint=True))
def run_command(workspace: str, command: str, directory: str = '.', timeout: int = 60) -> dict[str, Any]:
    return call('run_command', {'workspace':workspace,'directory':directory,'command_sha256':__import__('hashlib').sha256(command.encode()).hexdigest()},
                lambda:remote_dev.run_command(CFG,workspace,command,directory,timeout))

@server.tool(title='Run project tests', description='Execute real tests and return exit code, stderr and stdout.',annotations=ToolAnnotations(readOnlyHint=False))
def run_tests(workspace: str, command: str = 'python3 -m unittest discover -s tests', timeout: int = 120) -> dict[str, Any]:
    return call('run_tests', {'workspace':workspace,'command_sha256':__import__('hashlib').sha256(command.encode()).hexdigest()},
                lambda:remote_dev.run_command(CFG,workspace,command,timeout=timeout))

@server.tool(title='Execute Git operation', description='Run Git status, diff, log, add, commit, branch, switch, checkout or restore directly in authorized workspace.',annotations=ToolAnnotations(readOnlyHint=False))
def git_operation(workspace: str, arguments: list[str], timeout: int = 60) -> dict[str, Any]:
    return call('git_operation', {'workspace':workspace,'operation':arguments[0] if arguments else 'none'},
                lambda:remote_dev.git(CFG,workspace,arguments,timeout))


def main():
    server.run(transport='streamable-http',host='127.0.0.1',port=int(CFG.get('remote_dev_port',8766)),
               json_response=True,stateless_http=True)

if __name__=='__main__':
    main()
