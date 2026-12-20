"""Evidence only: read-only fake network; these expectations fail on V51, no real calls."""
import http.client
import urllib.error
import unittest
from runner.kv import KV,KVError,KVTimeout

class Reply:
    status=200
    def __init__(self,body,before_read=lambda:None):self.body=body;self.before_read=before_read
    def __enter__(self):return self
    def __exit__(self,*args):return False
    def read(self,n=-1):
        self.before_read()
        if n<0:n=len(self.body)
        out,self.body=self.body[:n],self.body[n:]
        return out

class Probe(unittest.TestCase):
    def test_read_success_after_deadline_is_refused(self):
        clock=[0]
        client=KV('https://kv.invalid','fixture',deadline=1,monotonic=lambda:clock[0],opener=lambda *a,**k:Reply(b'ok',lambda:clock.__setitem__(0,2)))
        with self.assertRaises(KVTimeout):client.get('x')
    def test_exhausted_network_error_is_typed(self):
        def opener(*a,**k):raise urllib.error.URLError('fixture DNS failure')
        client=KV('https://kv.invalid','fixture',sleep=lambda _:None,opener=opener)
        with self.assertRaises(KVError):client.get('x')
    def test_truncated_body_is_typed(self):
        def fail():raise http.client.IncompleteRead(b'x',1)
        client=KV('https://kv.invalid','fixture',sleep=lambda _:None,opener=lambda *a,**k:Reply(b'',fail))
        with self.assertRaises(KVError):client.get('x')
    def test_get_over_kv_limit_is_refused(self):
        client=KV('https://kv.invalid','fixture',sleep=lambda _:None,opener=lambda *a,**k:Reply(b'x'*(25*1024*1024+1)))
        with self.assertRaises(KVError):client.get('x')

if __name__=='__main__': unittest.main(verbosity=2)
