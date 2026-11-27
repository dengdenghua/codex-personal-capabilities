import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('runtime_manager',ROOT/'scripts/runtime_manager.py')
rt=importlib.util.module_from_spec(spec);spec.loader.exec_module(rt)

class RuntimeTests(unittest.TestCase):
    def test_node_version_matches_rea_engine_range(self):
        for version in ['22.23.4','24.22.1','26.12.1','27.0.0']:self.assertTrue(rt.node_supported(version))
        for version in ['22.23.3','24.19.0','25.0.0','26.12.0']:self.assertFalse(rt.node_supported(version))
    def test_upgrade_repairs_managed_defaults(self):
        old={'servers':{'rea':{'managed_by':'codex-personal-capabilities','env':{'REA_MCP_INPUT_SCHEMA_PROFILE':'standard','CUSTOM':'preserved'}}}}
        new,_=rt.merge_config(old,{'rea':{'managed_by':'codex-personal-capabilities','env':{'REA_MCP_INPUT_SCHEMA_PROFILE':'compact'}}})
        self.assertEqual(new['servers']['rea']['env'],{'REA_MCP_INPUT_SCHEMA_PROFILE':'compact','CUSTOM':'preserved'})
    def test_no_private_state_in_repo(self):
        with self.assertRaises(ValueError):rt.safe_outside_repo(ROOT/'private-data')
    def test_preserve_custom_servers(self):
        old={'servers':{'demo':{'command':'custom','env':{'PRIVATE_SETTING':'local'}}},'other':42}
        new,preserved=rt.merge_config(old,{'demo':{'command':'managed'}})
        self.assertEqual(new,old);self.assertEqual(preserved,['demo'])
    def test_upgrade_managed_preserves_local_settings(self):
        old={'servers':{'demo':{'managed_by':'codex-personal-capabilities','command':'old','env':{'PRIVATE_SETTING':'local'}}}}
        new,_=rt.merge_config(old,{'demo':{'managed_by':'codex-personal-capabilities','command':'new','env':{'NEW':'value'}}})
        self.assertEqual(new['servers']['demo']['command'],'new')
        self.assertEqual(new['servers']['demo']['env']['PRIVATE_SETTING'],'local')
    def test_all_sources_bundled(self):
        for name,service in rt.SERVERS.items():
            root,files=rt.source_files(service)
            self.assertTrue(files,name)
            if 'requirements' in service:self.assertTrue((root/service['requirements']).is_file())
            if 'entry' in service:self.assertTrue((root/service['entry']).is_file())
    def test_probe_never_calls_a_tool(self):
        code='''import sys,json
for line in sys.stdin:
 r=json.loads(line)
 if r['method']=='initialize':out={'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'fake','version':'1'}}
 elif r['method']=='tools/list':out={'tools':[{'name':'example'}]}
 elif r['method']=='notifications/initialized':continue
 else:raise RuntimeError('unexpected native operation')
 print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':out}),flush=True)
'''
        result=rt.probe({'command':sys.executable,'args':['-u','-c',code]},timeout=3)
        self.assertEqual(result['tools'],1);self.assertEqual(result['native_operations'],'not_called')
    def test_missing_command_report(self):
        with patch.object(rt,'native_discovery',return_value={}):
            result=rt.doctor({'servers':{'blender_official':{'command':'nonexistent-personal-mcp-command','args':[]}}},['blender_official'])
        self.assertEqual(result['services']['blender_official']['status'],'failed')
    def test_windows_only_report(self):
        with patch.object(rt.os,'name','posix'),patch.object(rt,'native_discovery',return_value={}):
            report=rt.doctor({},['solidworks_local'])
        self.assertEqual(report['services']['solidworks_local']['status'],'unsupported_platform')
    def test_private_sw_state_path(self):
        source=(ROOT/'plugins/solidworks-control/server/jobs.py').read_text(encoding='utf8')
        self.assertIn("JOBS=DATA/'jobs'",source)
        self.assertNotIn("JOBS=ROOT/'jobs'",source)
    def test_write_json_cleans_temp_file_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'config.json'
            with self.assertRaises(TypeError):
                rt.write_json(target,{'unserializable':object()})
            self.assertEqual(list(Path(tmp).iterdir()),[])
    def test_blender_socket_server_loopback_exclusive_and_token_auth(self):
        import threading
        import types
        pkg_dir=ROOT/'plugins/blender-control/server/addon/blender_mcp_addon'
        conn_path=ROOT/'plugins/blender-control/server/mcp/blmcp/tools_helpers/connection.py'
        conn_spec=importlib.util.spec_from_file_location('blmcp_connection',conn_path)
        conn_helper=importlib.util.module_from_spec(conn_spec);conn_spec.loader.exec_module(conn_helper)
        fake_pkg=types.ModuleType('blender_mcp_addon');fake_pkg.__path__=[str(pkg_dir)]
        fake_bpy=types.ModuleType('bpy');fake_ops=types.ModuleType('bpy.ops')
        fake_ops._op_create_function=lambda module,func:(lambda *a,**k:None)
        fake_bpy.ops=fake_ops
        with patch.dict(sys.modules,{'blender_mcp_addon':fake_pkg,'bpy':fake_bpy,'bpy.ops':fake_ops}):
            from blender_mcp_addon import mcp_to_blender_server as srv
            with patch.dict(os.environ,{},clear=False):
                os.environ.pop('BLENDER_MCP_ALLOW_REMOTE',None)
                with self.assertRaises(ValueError):
                    srv.start('0.0.0.0',0)
            srv.start('127.0.0.1',0)
            try:
                port=srv._state.sock.getsockname()[1]
                if sys.platform=='win32' and hasattr(srv.socket,'SO_EXCLUSIVEADDRUSE'):
                    import socket
                    dup=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
                    try:
                        dup.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                        with self.assertRaises(OSError):
                            dup.bind(('127.0.0.1',port))
                    finally:
                        dup.close()
                with patch.dict(os.environ,{'BLENDER_MCP_TOKEN':'shared-test-token','BLENDER_MCP_HOST':'127.0.0.1','BLENDER_MCP_PORT':str(port)}):
                    bad_res,_=srv._execute_code_from_request(b'{"type":"execute","code":"result={\'ok\':1}","strict_json":true}')
                    self.assertEqual(bad_res.response['status'],'error')
                    self.assertIn('Unauthorized',str(bad_res.response['message']))
                    t=threading.Thread(target=srv.poll_blocking,kwargs={'timeout':2.0},daemon=True)
                    t.start()
                    ok_res=conn_helper.send_code('result = {"val": 7}',strict_json=True)
                    t.join(timeout=2.0)
                    self.assertEqual(ok_res,{'status':'ok','result':{'val':7}})
            finally:
                srv.stop()

if __name__=='__main__':unittest.main()
