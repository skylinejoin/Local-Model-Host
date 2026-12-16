"""Small finite CPU-only demo. No game or model required."""
import time
end=time.monotonic()+5
n=0
while time.monotonic()<end: n+=1
print('demo iterations:',n)
