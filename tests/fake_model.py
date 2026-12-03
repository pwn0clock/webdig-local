"""Stand-in for `ollama run <model>` or any text-in/text-out model CLI: prompt on stdin, one action line on stdout."""
import sys
sys.path.insert(0, __file__.rsplit("/", 1)[0])
from fixture_site import model_policy
print(model_policy(sys.stdin.read(), "a"))
