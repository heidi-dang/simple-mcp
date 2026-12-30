"""Remote development executes real code while rejecting path escape and secrets."""
import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import remote_dev


class RemoteDevelopmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.project = self.base/'project'
        self.project.mkdir()
        self.outside = self.base/'outside.txt'
        self.outside.write_text('private')
        self.cfg = {'remote_dev_roots': [str(self.project)]}
        self.root = str(self.project)

    def test_read_write_edit_create_and_list(self):
        remote_dev.make_directory(self.cfg,self.root,'src/nested')
        result=remote_dev.write_file(self.cfg,self.root,'src/nested/main.py','print("hello")\n')
        self.assertTrue(result['changed'])
        files=remote_dev.list_files(self.cfg,self.root,'src/nested')['files']
        self.assertEqual(files,[{'name':'main.py','directory':False}])
        loaded=remote_dev.read_file(self.cfg,self.root,'src/nested/main.py')
        self.assertEqual(loaded['content'],'print("hello")\n')
        edited=remote_dev.edit_file(self.cfg,self.root,'src/nested/main.py','hello','world',loaded['sha256'])
        self.assertTrue(edited['changed'])
        self.assertIn('world',remote_dev.read_file(self.cfg,self.root,'src/nested/main.py')['content'])
        with self.assertRaises(remote_dev.WorkspaceError):
            remote_dev.write_file(self.cfg,self.root,'src/nested/main.py','oops',loaded['sha256'])

    def test_path_traversal_symlinks_and_secrets_blocked(self):
        (self.project/'linked').symlink_to(self.base)
        for name in ('../outside.txt','linked/outside.txt','.ssh/id_rsa','.env', '.git/config','/etc/passwd'):
            with self.subTest(name=name):
                with self.assertRaises(remote_dev.WorkspaceError):
                    remote_dev.read_file(self.cfg,self.root,name)
        with self.assertRaises(remote_dev.WorkspaceError):
            remote_dev.resolve(self.cfg,str(self.base),'.')
        self.assertEqual(self.outside.read_text(),'private')

    def test_file_aliases_are_rejected(self):
        protected = self.project / '.env'
        protected.write_text('fixture only')
        (self.project / 'alias.txt').symlink_to(protected)
        os.link(self.outside, self.project / 'hardlink.txt')
        for name in ('alias.txt', 'hardlink.txt'):
            with self.subTest(name=name):
                with self.assertRaises(remote_dev.WorkspaceError):
                    remote_dev.read_file(self.cfg, self.root, name)
                with self.assertRaises(remote_dev.WorkspaceError):
                    remote_dev.write_file(self.cfg, self.root, name, 'changed')
        self.assertEqual(self.outside.read_text(), 'private')
        self.assertEqual(protected.read_text(), 'fixture only')

    def test_invalid_root_configuration(self):
        with self.assertRaises(remote_dev.WorkspaceError):
            remote_dev.roots({'remote_dev_roots': self.root})

    def test_actual_command_tests_dependencies_and_git(self):
        remote_dev.write_file(self.cfg,self.root,'app.py','print(2+3)\n')
        try:
            executed=remote_dev.run_command(self.cfg,self.root,'python3 app.py')
        except remote_dev.WorkspaceError as exc:
            self.skipTest(f'OS sandbox unavailable: {exc}')
        if not executed['ok'] and 'bwrap:' in executed['stderr']:
            self.skipTest('OS sandbox not permitted by host kernel')
        self.assertTrue(executed['ok'],executed)
        self.assertEqual(executed['stdout'].strip(),'5')
        remote_dev.make_directory(self.cfg,self.root,'tests')
        remote_dev.write_file(self.cfg,self.root,'tests/test_app.py',
            'import unittest\nclass TestApp(unittest.TestCase):\n def test_math(self):\n  self.assertEqual(2+3,5)\n')
        tested=remote_dev.run_command(self.cfg,self.root,'python3 -m unittest discover -s tests')
        self.assertTrue(tested['ok'],tested)
        self.assertIn('OK',tested['stderr'])
        initial=remote_dev.run_command(self.cfg,self.root,'git init -q')
        self.assertTrue(initial['ok'],initial)
        self.assertTrue(remote_dev.git(self.cfg,self.root,['status','--short'])['ok'])
        self.assertTrue(remote_dev.git(self.cfg,self.root,['add','app.py'])['ok'])
        self.assertTrue(remote_dev.git(self.cfg,self.root,['diff','--cached','--stat'])['ok'])

    def test_privileged_command_rejected(self):
        with self.assertRaises(remote_dev.WorkspaceError):
            remote_dev.run_command(self.cfg,self.root,'sudo id')

    def test_missing_configuration_fails_closed(self):
        with self.assertRaises(remote_dev.WorkspaceError):
            remote_dev.resolve({},self.root)

if __name__=='__main__':
    unittest.main()
