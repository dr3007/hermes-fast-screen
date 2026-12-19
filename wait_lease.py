import time,sys
from bots.desktop import lease
t=time.time()
while lease.get().holder!="agent" and time.time()-t<240: time.sleep(0.5)
print(lease.get().holder, round(time.time()-t,1))
