"""
Solana Blockchain Integration for Immutable Audit Trails
Creates cryptographically verifiable records of classification decisions
"""
import hashlib
import json
import time
from typing import Dict, Optional
try:
    from solana.rpc.api import Client
    from solders.keypair import Keypair
    from solders.pubkey import Pubkey
    from solders.instruction import Instruction
    from solders.transaction import Transaction
    from solders.message import Message
except ImportError:
    Client = None
    Keypair = None
    Pubkey = None
    Instruction = None
    Transaction = None
    Message = None

from ..config import Config


class SolanaAuditTrail:
    """Manages immutable audit trails on Solana blockchain"""

    def __init__(self):
        """Initialize Solana client and keypair"""
        if Client is not None:
            self.client = Client(Config.SOLANA_CLUSTER_URL)
            self.keypair = Keypair()
            self.memo_program_id = Pubkey.from_string("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr")
        else:
            self.client = None
            self.keypair = None
            self.memo_program_id = None

    def _get_cluster_param(self) -> Optional[str]:
        """
        Derive the cluster parameter for Solana Explorer from the RPC URL

        Returns:
            Cluster parameter string for explorer URL or None if custom/local
        """
        cluster_url = Config.SOLANA_CLUSTER_URL.lower()

        if 'mainnet' in cluster_url:
            return 'mainnet-beta'
        elif 'devnet' in cluster_url:
            return 'devnet'
        elif 'testnet' in cluster_url:
            return 'testnet'
        else:
            # Custom RPC endpoint - no public explorer link available
            return None

    def _create_explorer_url(self, tx_hash: str, is_simulated: bool = False) -> Optional[str]:
        """Create Solana Explorer URL for a transaction, or None on a custom cluster"""
        cluster_param = self._get_cluster_param()

        if cluster_param is None:
            # Custom RPC - no explorer link available
            return None

        if is_simulated:
            # Simulated transactions won't exist on explorer, but we provide the URL format
            # with a note that it's simulated
            return None

        return f"https://explorer.solana.com/tx/{tx_hash}?cluster={cluster_param}"

    def create_audit_hash(self, classification_result: Dict) -> str:
        """SHA-256 hash of the classification result"""
        audit_data = {
            'document_id': classification_result['document_id'],
            'final_category': classification_result['final_category'],
            'confidence_score': classification_result['confidence_score'],
            'reasoning_summary': classification_result['reasoning_summary'],
            'citation_snippet': classification_result['citation_snippet'],
            'timestamp': classification_result.get('timestamp', int(time.time()))
        }

        data_string = json.dumps(audit_data, sort_keys=True)
        hash_object = hashlib.sha256(data_string.encode())
        return hash_object.hexdigest()

    def record_to_blockchain(self, classification_result: Dict) -> Optional[Dict]:
        """Record classification result to Solana blockchain"""
        try:
            audit_hash = self.create_audit_hash(classification_result)

            print(f"Creating blockchain audit record...")
            print(f"Audit Hash: {audit_hash}")

            memo_data = f"AUDIT:{classification_result['document_id']}:{classification_result['final_category']}:{audit_hash}"

            # Ensure memo data is not too long (max 566 bytes for memo)
            if len(memo_data.encode('utf-8')) > 566:
                memo_data = memo_data[:566]

            memo_instruction = Instruction(
                program_id=self.memo_program_id,
                accounts=[],
                data=memo_data.encode('utf-8')
            )

            try:
                blockhash_resp = self.client.get_latest_blockhash()
                recent_blockhash = blockhash_resp.value.blockhash
            except Exception as e:
                print(f"Warning: Could not get blockhash from cluster: {e}")
                print("Using simulated transaction hash for demo purposes")

                # For demo/testing when devnet is unavailable
                simulated_tx_hash = hashlib.sha256(
                    f"{audit_hash}:{time.time()}".encode()
                ).hexdigest()

                return {
                    'transaction_hash': simulated_tx_hash,
                    'audit_hash': audit_hash,
                    'document_id': classification_result['document_id'],
                    'category': classification_result['final_category'],
                    'timestamp': int(time.time()),
                    'cluster': Config.SOLANA_CLUSTER_URL,
                    'status': 'SIMULATED',
                    'memo': memo_data
                }

            message = Message.new_with_blockhash(
                [memo_instruction],
                self.keypair.pubkey(),
                recent_blockhash
            )

            transaction = Transaction([self.keypair], message, recent_blockhash)

            response = self.client.send_transaction(transaction)

            tx_hash = str(response.value)
            print(f"Transaction sent: {tx_hash}")

            # Wait for confirmation (with timeout)
            max_retries = 10
            for i in range(max_retries):
                try:
                    status = self.client.get_signature_statuses([tx_hash])
                    if status.value[0] is not None:
                        print(f"Transaction confirmed!")
                        break
                except Exception:
                    pass
                time.sleep(2)

            response = {
                'transaction_hash': tx_hash,
                'audit_hash': audit_hash,
                'document_id': classification_result['document_id'],
                'category': classification_result['final_category'],
                'timestamp': int(time.time()),
                'cluster': Config.SOLANA_CLUSTER_URL,
                'status': 'CONFIRMED'
            }

            # Add explorer URL if available (only for public clusters)
            explorer_url = self._create_explorer_url(tx_hash, is_simulated=False)
            if explorer_url:
                response['explorer_url'] = explorer_url

            return response

        except Exception as e:
            print(f"Blockchain recording error: {e}")
            print("Creating simulated audit record for demo...")

            # Fallback to simulated hash
            audit_hash = self.create_audit_hash(classification_result)
            simulated_tx_hash = hashlib.sha256(
                f"{audit_hash}:{time.time()}".encode()
            ).hexdigest()

            return {
                'transaction_hash': simulated_tx_hash,
                'audit_hash': audit_hash,
                'document_id': classification_result['document_id'],
                'category': classification_result['final_category'],
                'timestamp': int(time.time()),
                'cluster': Config.SOLANA_CLUSTER_URL,
                'status': 'SIMULATED',
                'error': str(e)
            }
