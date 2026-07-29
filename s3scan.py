import asyncio
import re
import logging
import json
import argparse
import uvloop
from aiobotocore.session import get_session
from tqdm.asyncio import tqdm
from tenacity import retry, stop_after_attempt, wait_exponential

# High-performance event loop policy for macOS/Linux
asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

# Setup Logging
logging.basicConfig(level=logging.ERROR, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Pre-compiled Regex Patterns for maximum CPU efficiency
PATTERNS = {
    'AWS_KEY': re.compile(r'AKIA[0-9A-Z]{16}'),
    'CREDIT_CARD': re.compile(r'\b(?:\d[ -]*?){13,16}\b'),
    'EMAIL': re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'),
    'SSN': re.compile(r'\b\d{3}-\d{2}-\d{4}\b'),
    'PRIVATE_KEY': re.compile(r'-----BEGIN (RSA|EC|OPENSSH|PGP) PRIVATE KEY-----')
}

class S3Scanner:
    def __init__(self, bucket_name, output_file):
        self.bucket = bucket_name
        self.output_file = output_file
        self.session = get_session()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
    async def scan_object(self, s3_client, key):
        """Streams S3 object content line-by-line without local disk storage."""
        try:
            response = await s3_client.get_object(Bucket=self.bucket, Key=key)
            async with response['Body'] as stream:
                line_no = 0
                async for line in stream:
                    line_no += 1
                    # Decode with error handling for binary non-text files
                    line_str = line.decode('utf-8', errors='ignore')
                    
                    for label, pattern in PATTERNS.items():
                        if pattern.search(line_str):
                            self.log_finding(key, label, line_no, line_str.strip())
        except Exception as e:
            logger.error(f"Failed to scan {key}: {e}")

    def log_finding(self, key, label, line, content):
        """Appends findings to JSONL output file."""
        finding = {
            "bucket": self.bucket,
            "key": key,
            "type": label,
            "line": line,
            "match": content[:100]  # Truncate content for report readability
        }
        with open(self.output_file, 'a') as f:
            f.write(json.dumps(finding) + '\n')

    async def run(self):
        async with self.session.create_client('s3') as client:
            # Enumerate all objects in the bucket
            paginator = client.get_paginator('list_objects_v2')
            keys = []
            async for page in paginator.paginate(Bucket=self.bucket):
                if 'Contents' in page:
                    keys.extend([obj['Key'] for obj in page['Contents']])
            
            if not keys:
                print("No objects found or bucket access denied.")
                return

            print(f"Scanning {len(keys)} objects...")
            
            # Semaphore to manage concurrent connections (100 is optimal for high-speed fiber)
            sem = asyncio.Semaphore(100)
            
            async def sem_task(key):
                async with sem:
                    await self.scan_object(client, key)
            
            # Execute tasks with progress bar
            await tqdm.gather(*(sem_task(k) for k in keys), desc="Processing")
            print(f"Scan complete. Results saved to {self.output_file}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Professional High-Performance S3 Scanner")
    parser.add_argument("--bucket", required=True, help="Target S3 bucket name")
    parser.add_argument("--output", default="findings.jsonl", help="Output file path")
    args = parser.parse_args()

    scanner = S3Scanner(args.bucket, args.output)
    asyncio.run(scanner.run())