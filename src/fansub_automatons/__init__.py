import os
import sys

__version__ = "1.2.1"
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["CUDA_CACHE_DISABLE"] = "1"
os.environ["PYTORCH_JIT"] = "0"
