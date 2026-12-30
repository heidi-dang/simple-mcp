from __future__ import annotations
import os
import httpx
OWNER='heidi-dang';REPO='simple-mcp';PR_NUMBER=int(os.environ.get('BUS_ISSUE_NUMBER','2'))
async def post_pr_comment(body:str,token:str|None=None)->dict:
    token=token or os.environ.get('GITHUB_TOKEN')
    if not token:raise RuntimeError('GITHUB_TOKEN is not configured')
    async with httpx.AsyncClient(timeout=30) as client:
        r=await client.post(f'https://api.github.com/repos/{OWNER}/{REPO}/issues/{PR_NUMBER}/comments',headers={'Authorization':f'Bearer {token}','Accept':'application/vnd.github+json','X-GitHub-Api-Version':'2022-11-28'},json={'body':body})
        r.raise_for_status();return r.json()
