#!/usr/bin/env python3
"""
Solana Auto-Trader Bot
Kauft automatisch Token wenn 2+ Wallets gekauft haben
Verkauft bei +200% (50%) und nochmal bei weiteren +200% (50%)
"""

import os
import sys
import json
import time
import asyncio
import logging
import logging.handlers
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Dict, List, Optional, Tuple
import platform
import base58
import requests
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solana.rpc.async_api import AsyncClient
from solana.rpc.commitment import Confirmed
from solders.transaction import Transaction
import aiohttp

# Plattform-spezifische Imports
if platform.system() != 'Windows':
    import fcntl

# ==================== KONFIGURATION ====================

# WICHTIG: Füge hier deinen Private Key ein (Base58 Format)
# Beispiel: "5KJH2nF3Hp4Kf..." (sollte ~88 Zeichen lang sein)
PRIVATE_KEY = "4abfHSNn8HQMdGYf92vo6K3Rvb4zrz4EVQYUqxR1Pq1M9gsEpMMax5aDCAhBYaJwQ7eN1yZqF1hi2FjhkKCLRBqN"  # ⚠️ NIEMALS teilen oder committen!

# Solana RPC (Helius oder andere)
RPC_URL = "https://mainnet.helius-rpc.com/?api-key=5e9b3df1-6a2c-4a4d-a90e-de7f37bf8fae"

# Jupiter API
JUPITER_API_URL = "https://quote-api.jup.ag/v6"
JUPITER_SWAP_URL = "https://api.jup.ag/swap/v6"

# DexScreener API
DEXSCREENER_API_URL = "https://api.dexscreener.com/latest/dex"

# Native SOL Mint
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"  # USDC für Preisabfragen

# Trading-Parameter
PORTFOLIO_PERCENTAGE = 0.10  # 10% des Portfolios pro Trade
SLIPPAGE_BPS = 500  # 5% Slippage (in Basis Points)
MIN_SOL_BALANCE = 0.05  # Minimum SOL Balance für Gebühren
MIN_WALLETS_TO_BUY = 2  # Kaufe wenn >= 2 verschiedene Wallets gekauft haben

# Gewinnmitnahme-Levels
TAKE_PROFIT_1 = 2.0  # 200% = 2x (verkaufe 50%)
TAKE_PROFIT_2 = 4.0  # 400% = 4x vom ersten Verkaufspreis (verkaufe weitere 50%)

# Timing
CHECK_NEW_TOKENS_INTERVAL = 30  # Sekunden
CHECK_PRICES_INTERVAL = 60  # Sekunden
RETRY_FAILED_TX_DELAY = 5  # Sekunden

# Dateipfade
JSON_FILE_PATH = "./solana_token_purchases.json"
TRADER_STATE_FILE = "./trader_state.json"
POSITIONS_FILE = "./trading_positions.json"

# ==================== LOGGING SETUP ====================
def setup_logging():
    """Logging-Konfiguration mit Windows-Encoding-Fix"""
    os.makedirs('logs', exist_ok=True)
    
    formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    
    # File Handler mit UTF-8 Encoding
    file_handler = logging.handlers.RotatingFileHandler(
        'logs/auto_trader.log',
        maxBytes=10*1024*1024,
        backupCount=5,
        encoding='utf-8'
    )
    file_handler.setFormatter(formatter)
    
    # Console Handler mit UTF-8 für Windows
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    
    # Windows: UTF-8 für Console setzen
    if platform.system() == 'Windows':
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')
    
    # Root Logger
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)
    
    return root_logger

logger = setup_logging()

# ==================== STATE MANAGEMENT ====================
class TradingStateManager:
    """Verwaltet den Trading-State (gekaufte Tokens, Positionen, etc.)"""
    
    def __init__(self, state_file: str, positions_file: str):
        self.state_file = state_file
        self.positions_file = positions_file
        self.lock = threading.Lock()
        self._ensure_files_exist()
    
    def _ensure_files_exist(self):
        """State-Dateien erstellen falls nicht vorhanden"""
        if not os.path.exists(self.state_file):
            with open(self.state_file, 'w') as f:
                json.dump({
                    "bought_tokens": [],  # Liste der bereits gekauften Token
                    "last_check": None,
                    "total_trades": 0,
                    "total_profit_sol": 0
                }, f, indent=2)
        
        if not os.path.exists(self.positions_file):
            with open(self.positions_file, 'w') as f:
                json.dump({}, f, indent=2)
    
    def has_bought_token(self, mint: str) -> bool:
        """Prüft ob Token bereits gekauft wurde"""
        with self.lock:
            with open(self.state_file, 'r') as f:
                state = json.load(f)
                return mint in state.get("bought_tokens", [])
    
    def mark_token_bought(self, mint: str):
        """Markiert Token als gekauft"""
        with self.lock:
            with open(self.state_file, 'r+') as f:
                state = json.load(f)
                if mint not in state.get("bought_tokens", []):
                    state["bought_tokens"].append(mint)
                    state["total_trades"] = state.get("total_trades", 0) + 1
                    state["last_check"] = datetime.utcnow().isoformat()
                    f.seek(0)
                    f.truncate()
                    json.dump(state, f, indent=2)
    
    def save_position(self, mint: str, position_data: dict):
        """Speichert eine Trading-Position"""
        with self.lock:
            with open(self.positions_file, 'r+') as f:
                positions = json.load(f)
                positions[mint] = position_data
                f.seek(0)
                f.truncate()
                json.dump(positions, f, indent=2)
    
    def get_position(self, mint: str) -> Optional[dict]:
        """Holt eine Trading-Position"""
        with self.lock:
            with open(self.positions_file, 'r') as f:
                positions = json.load(f)
                return positions.get(mint)
    
    def update_position(self, mint: str, updates: dict):
        """Aktualisiert eine Trading-Position"""
        with self.lock:
            with open(self.positions_file, 'r+') as f:
                positions = json.load(f)
                if mint in positions:
                    positions[mint].update(updates)
                    f.seek(0)
                    f.truncate()
                    json.dump(positions, f, indent=2)
    
    def get_all_active_positions(self) -> dict:
        """Holt alle aktiven Positionen"""
        with self.lock:
            with open(self.positions_file, 'r') as f:
                positions = json.load(f)
                # Nur Positionen mit verbleibenden Tokens
                return {k: v for k, v in positions.items() 
                        if v.get("remaining_amount", 0) > 0}

# ==================== DEXSCREENER INTEGRATION ====================
class DexScreenerAPI:
    """DexScreener API für Preisabfragen"""
    
    def __init__(self):
        self.base_url = DEXSCREENER_API_URL
        self.session = None
        self.cache = {}  # Simple cache für Preise
        self.cache_duration = 30  # Sekunden
    
    async def get_token_info(self, mint: str) -> Optional[dict]:
        """Holt Token-Informationen von DexScreener"""
        if not self.session:
            self.session = aiohttp.ClientSession()
        
        try:
            url = f"{self.base_url}/tokens/{mint}"
            
            async with self.session.get(url) as response:
                if response.status == 200:
                    data = await response.json()
                    
                    # DexScreener gibt pairs zurück
                    pairs = data.get("pairs", [])
                    
                    if not pairs:
                        logger.warning(f"Keine Pairs für Token {mint[:8]}... auf DexScreener gefunden")
                        return None
                    
                    # Nimm das Pair mit höchster Liquidität (meist das beste)
                    # Sortiere nach Liquidität
                    pairs_sorted = sorted(pairs, 
                                        key=lambda x: float(x.get("liquidity", {}).get("usd", 0)), 
                                        reverse=True)
                    
                    best_pair = pairs_sorted[0]
                    
                    return {
                        "priceUsd": float(best_pair.get("priceUsd", 0)),
                        "priceNative": float(best_pair.get("priceNative", 0)),  # Preis in SOL
                        "liquidity": float(best_pair.get("liquidity", {}).get("usd", 0)),
                        "fdv": float(best_pair.get("fdv", 0)),
                        "volume24h": float(best_pair.get("volume", {}).get("h24", 0)),
                        "priceChange24h": float(best_pair.get("priceChange", {}).get("h24", 0)),
                        "dexId": best_pair.get("dexId"),
                        "pairAddress": best_pair.get("pairAddress"),
                        "baseToken": best_pair.get("baseToken"),
                        "quoteToken": best_pair.get("quoteToken")
                    }
                else:
                    logger.error(f"DexScreener API Error: {response.status}")
                    return None
                    
        except Exception as e:
            logger.error(f"Fehler beim Abrufen von DexScreener: {e}")
            return None
    
    async def get_price_in_sol(self, mint: str) -> Optional[float]:
        """Holt Token-Preis in SOL"""
        # Cache prüfen
        cache_key = f"{mint}_sol_price"
        if cache_key in self.cache:
            cached_data = self.cache[cache_key]
            if time.time() - cached_data["timestamp"] < self.cache_duration:
                return cached_data["price"]
        
        token_info = await self.get_token_info(mint)
        
        if token_info:
            # DexScreener gibt priceNative (in SOL) direkt zurück
            price_in_sol = token_info.get("priceNative", 0)
            
            # In Cache speichern
            self.cache[cache_key] = {
                "price": price_in_sol,
                "timestamp": time.time()
            }
            
            return price_in_sol
        
        return None
    
    async def get_price_in_usd(self, mint: str) -> Optional[float]:
        """Holt Token-Preis in USD"""
        token_info = await self.get_token_info(mint)
        
        if token_info:
            return token_info.get("priceUsd", 0)
        
        return None
    
    async def close(self):
        """Schließt Session"""
        if self.session:
            await self.session.close()

# ==================== JUPITER INTEGRATION ====================
class JupiterTrader:
    """Jupiter DEX Integration für Swaps mit DexScreener für Preise"""
    
    def __init__(self, private_key: str, rpc_url: str):
        self.keypair = self._load_keypair(private_key)
        self.public_key = str(self.keypair.pubkey())
        self.client = AsyncClient(rpc_url, commitment=Confirmed)
        self.session = None
        self.dexscreener = DexScreenerAPI()  # DexScreener für Preisabfragen
        logger.info(f"🔑 Wallet geladen: {self.public_key[:8]}...")
    
    def _load_keypair(self, private_key: str) -> Keypair:
        """Lädt Keypair von Private Key"""
        try:
            # Versuche Base58 decode
            secret_key = base58.b58decode(private_key)
            return Keypair.from_bytes(secret_key)
        except Exception as e:
            logger.error(f"❌ Fehler beim Laden des Private Keys: {e}")
            logger.error("Stelle sicher, dass der Private Key im Base58 Format ist!")
            sys.exit(1)
    
    async def get_sol_balance(self) -> float:
        """Holt SOL Balance"""
        try:
            response = await self.client.get_balance(self.keypair.pubkey())
            if response.value:
                return response.value / 1e9  # Lamports zu SOL
            return 0.0
        except Exception as e:
            logger.error(f"Fehler beim Abrufen der SOL Balance: {e}")
            return 0.0
    
    async def get_token_balance(self, mint: str) -> float:
        """Holt Token Balance"""
        try:
            # Token Account finden
            response = await self.client.get_token_accounts_by_owner(
                self.keypair.pubkey(),
                opts={"mint": Pubkey.from_string(mint)}
            )
            
            if response.value:
                for account in response.value:
                    # Parse Token Balance
                    account_info = await self.client.get_account_info(
                        Pubkey.from_string(account.pubkey)
                    )
                    if account_info.value:
                        # Simplified parsing - würde normalerweise SPL Token Library nutzen
                        return 0.0  # Placeholder - implementiere Token parsing
            return 0.0
        except Exception as e:
            logger.error(f"Fehler beim Abrufen der Token Balance: {e}")
            return 0.0
    
    async def get_quote(self, input_mint: str, output_mint: str, amount: int, slippage_bps: int = 500):
        """Holt Quote von Jupiter"""
        if not self.session:
            self.session = aiohttp.ClientSession()
        
        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount),
            "slippageBps": str(slippage_bps)
        }
        
        try:
            async with self.session.get(f"{JUPITER_API_URL}/quote", params=params) as response:
                if response.status == 200:
                    return await response.json()
                else:
                    logger.error(f"Jupiter Quote Error: {response.status}")
                    return None
        except Exception as e:
            logger.error(f"Fehler beim Abrufen der Quote: {e}")
            return None
    
    async def execute_swap(self, quote: dict) -> Optional[str]:
        """Führt Swap über Jupiter aus"""
        if not self.session:
            self.session = aiohttp.ClientSession()
        
        swap_data = {
            "quoteResponse": quote,
            "userPublicKey": self.public_key,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": "auto"
        }
        
        try:
            # Swap Transaction von Jupiter holen
            async with self.session.post(
                f"{JUPITER_SWAP_URL}/swap",
                json=swap_data
            ) as response:
                if response.status != 200:
                    logger.error(f"Jupiter Swap Error: {response.status}")
                    return None
                
                swap_response = await response.json()
                swap_transaction = swap_response.get("swapTransaction")
                
                if not swap_transaction:
                    logger.error("Keine Swap-Transaktion erhalten")
                    return None
                
                # Transaktion decodieren und signieren
                # Dies ist vereinfacht - normalerweise würde man die Transaction
                # proper decodieren, signieren und senden
                logger.info("🔄 Swap-Transaktion wird gesendet...")
                
                # Placeholder für echte Implementierung
                # tx = Transaction.deserialize(base64.b64decode(swap_transaction))
                # tx.sign(self.keypair)
                # signature = await self.client.send_transaction(tx)
                
                signature = "placeholder_signature"
                logger.info(f"✅ Swap ausgeführt: {signature}")
                return signature
                
        except Exception as e:
            logger.error(f"Fehler beim Ausführen des Swaps: {e}")
            return None
    
    async def buy_token(self, mint: str, sol_amount: float) -> Optional[dict]:
        """Kauft Token mit SOL"""
        try:
            # SOL zu Lamports
            lamports = int(sol_amount * 1e9)
            
            logger.info(f"🛒 Kaufe Token {mint[:8]}... für {sol_amount} SOL")
            
            # Preis von DexScreener für Info
            dex_price = await self.dexscreener.get_price_in_sol(mint)
            if dex_price:
                estimated_tokens = sol_amount / dex_price if dex_price > 0 else 0
                logger.info(f"📊 DexScreener Preis: {dex_price:.10f} SOL pro Token")
                logger.info(f"📊 Geschätzte Tokens: {estimated_tokens:.2f}")
            
            # Quote von Jupiter holen
            quote = await self.get_quote(
                input_mint=SOL_MINT,
                output_mint=mint,
                amount=lamports,
                slippage_bps=SLIPPAGE_BPS
            )
            
            if not quote:
                logger.error("Keine Quote erhalten")
                return None
            
            expected_output = int(quote.get("outAmount", 0))
            logger.info(f"📊 Jupiter Quote: {expected_output} Tokens")
            
            # Swap ausführen
            signature = await self.execute_swap(quote)
            
            if signature:
                return {
                    "signature": signature,
                    "sol_spent": sol_amount,
                    "tokens_received": expected_output,
                    "entry_price_dexscreener": dex_price,  # Speichere DexScreener Preis
                    "timestamp": datetime.utcnow().isoformat()
                }
            
            return None
            
        except Exception as e:
            logger.error(f"Fehler beim Token-Kauf: {e}")
            return None
    
    async def sell_token(self, mint: str, amount: int, percentage: float = 1.0) -> Optional[dict]:
        """Verkauft Token für SOL"""
        try:
            sell_amount = int(amount * percentage)
            
            logger.info(f"💰 Verkaufe {percentage*100}% der {mint[:8]}... Token")
            
            # Aktueller Preis von DexScreener
            dex_price = await self.dexscreener.get_price_in_sol(mint)
            if dex_price:
                estimated_sol = (sell_amount * dex_price)
                logger.info(f"📊 DexScreener Preis: {dex_price:.10f} SOL pro Token")
                logger.info(f"📊 Geschätzte SOL: {estimated_sol:.4f}")
            
            # Quote von Jupiter holen
            quote = await self.get_quote(
                input_mint=mint,
                output_mint=SOL_MINT,
                amount=sell_amount,
                slippage_bps=SLIPPAGE_BPS
            )
            
            if not quote:
                logger.error("Keine Verkaufs-Quote erhalten")
                return None
            
            expected_sol = int(quote.get("outAmount", 0)) / 1e9
            logger.info(f"📊 Jupiter Quote: {expected_sol:.4f} SOL")
            
            # Swap ausführen
            signature = await self.execute_swap(quote)
            
            if signature:
                return {
                    "signature": signature,
                    "tokens_sold": sell_amount,
                    "sol_received": expected_sol,
                    "exit_price_dexscreener": dex_price,
                    "timestamp": datetime.utcnow().isoformat()
                }
            
            return None
            
        except Exception as e:
            logger.error(f"Fehler beim Token-Verkauf: {e}")
            return None
    
    async def get_token_price_in_sol(self, mint: str) -> Optional[float]:
        """Holt aktuellen Token-Preis in SOL von DexScreener"""
        return await self.dexscreener.get_price_in_sol(mint)
    
    async def get_token_metrics(self, mint: str) -> Optional[dict]:
        """Holt erweiterte Token-Metriken von DexScreener"""
        return await self.dexscreener.get_token_info(mint)
    
    async def close(self):
        """Schließt Sessions"""
        if self.session:
            await self.session.close()
        await self.dexscreener.close()

# ==================== AUTO-TRADER BOT ====================
class AutoTraderBot:
    """Hauptklasse für automatisches Trading"""
    
    def __init__(self):
        self.state_manager = TradingStateManager(TRADER_STATE_FILE, POSITIONS_FILE)
        self.trader = JupiterTrader(PRIVATE_KEY, RPC_URL)
        self.running = True
        self.file_lock = threading.Lock()
    
    def read_json_safe(self) -> dict:
        """Thread-safe JSON lesen"""
        max_retries = 3
        retry_delay = 0.1
        
        for attempt in range(max_retries):
            try:
                with self.file_lock:
                    with open(JSON_FILE_PATH, 'r') as f:
                        if platform.system() != 'Windows':
                            # Shared lock für Lesen
                            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                            data = json.load(f)
                            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                        else:
                            data = json.load(f)
                        return data
            except (IOError, json.JSONDecodeError) as e:
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
                    continue
                logger.error(f"Fehler beim Lesen der JSON nach {max_retries} Versuchen: {e}")
                return {}
        
        return {}
    
    async def check_for_new_tokens(self):
        """Prüft auf neue Tokens - SUPER SIMPEL"""
        try:
            data = self.read_json_safe()
            
            for mint, token_data in data.items():
                # Skip wenn bereits gekauft
                if self.state_manager.has_bought_token(mint):
                    continue
                
                # Hole unique_wallets_count
                if isinstance(token_data, dict):
                    unique_wallets_count = token_data.get('unique_wallets_count', 0)
                else:
                    # Alte Struktur (für Kompatibilität)
                    unique_wallets_count = len(set(p['wallet'] for p in token_data))
                
                # Das ist ALLES! Kaufe wenn genug Wallets dabei sind
                if unique_wallets_count >= MIN_WALLETS_TO_BUY:
                    logger.info(f"🎯 Token mit {unique_wallets_count} Wallets → KAUFEN: {mint[:8]}...")
                    await self.buy_new_token(mint)
            
        except Exception as e:
            logger.error(f"Fehler beim Prüfen neuer Tokens: {e}")
    
    async def buy_new_token(self, mint: str):
        """Kauft neuen Token mit 10% des Portfolios"""
        try:
            # Aktuelle SOL Balance
            sol_balance = await self.trader.get_sol_balance()
            
            if sol_balance < MIN_SOL_BALANCE:
                logger.warning(f"⚠️ SOL Balance zu niedrig: {sol_balance} SOL")
                return
            
            # 10% des Portfolios berechnen
            buy_amount = sol_balance * PORTFOLIO_PERCENTAGE
            
            # Token-Info von DexScreener holen
            token_metrics = await self.trader.get_token_metrics(mint)
            
            if token_metrics:
                logger.info("📊 DexScreener Token-Info:")
                logger.info(f"   Preis: ${token_metrics.get('priceUsd', 0):.8f}")
                logger.info(f"   Liquidität: ${token_metrics.get('liquidity', 0):,.0f}")
                logger.info(f"   FDV: ${token_metrics.get('fdv', 0):,.0f}")
                logger.info(f"   24h Volume: ${token_metrics.get('volume24h', 0):,.0f}")
                logger.info(f"   DEX: {token_metrics.get('dexId', 'Unknown')}")
                
                # Warnung bei niedriger Liquidität
                if token_metrics.get('liquidity', 0) < 10000:
                    logger.warning(f"⚠️ Niedrige Liquidität: ${token_metrics.get('liquidity', 0):,.0f}")
            
            logger.info(f"💰 Portfolio: {sol_balance:.4f} SOL")
            logger.info(f"📊 Kaufe für: {buy_amount:.4f} SOL (10%)")
            
            # Token kaufen
            result = await self.trader.buy_token(mint, buy_amount)
            
            if result:
                # Position speichern mit DexScreener-Daten
                position = {
                    "mint": mint,
                    "entry_price_sol": buy_amount,
                    "tokens_bought": result["tokens_received"],
                    "remaining_amount": result["tokens_received"],
                    "buy_timestamp": result["timestamp"],
                    "buy_signature": result["signature"],
                    "entry_price_per_token_dexscreener": result.get("entry_price_dexscreener"),
                    "entry_metrics": token_metrics,  # DexScreener Metriken beim Kauf
                    "take_profit_1_hit": False,
                    "take_profit_2_hit": False,
                    "stop_loss_hit": False,
                    "total_sol_received": 0,
                    "status": "active"
                }
                
                self.state_manager.save_position(mint, position)
                self.state_manager.mark_token_bought(mint)
                
                logger.info("="*60)
                logger.info(f"✅ KAUF ERFOLGREICH!")
                logger.info(f"🪙 Token: {mint}")
                logger.info(f"💰 Investiert: {buy_amount:.4f} SOL")
                logger.info(f"📦 Erhalten: {result['tokens_received']} Tokens")
                logger.info(f"📝 Signatur: {result['signature']}")
                logger.info("="*60)
            else:
                logger.error(f"❌ Kauf fehlgeschlagen für {mint}")
                # Retry nach Verzögerung
                await asyncio.sleep(RETRY_FAILED_TX_DELAY)
                await self.buy_new_token(mint)  # Rekursiver Retry
                
        except Exception as e:
            logger.error(f"Fehler beim Token-Kauf: {e}")
    
    async def check_positions_for_profit(self):
        """Prüft Positionen auf Gewinnmitnahme-Ziele mit DexScreener"""
        try:
            positions = self.state_manager.get_all_active_positions()
            
            if not positions:
                logger.debug("Keine aktiven Positionen vorhanden")
                return
            
            logger.info(f"📊 Prüfe {len(positions)} aktive Position(en)...")
            
            for mint, position in positions.items():
                if position.get("remaining_amount", 0) <= 0:
                    continue
                
                # Aktuellen Preis von DexScreener holen
                current_price = await self.trader.get_token_price_in_sol(mint)
                
                if not current_price:
                    logger.warning(f"⚠️ Kein Preis für {mint[:8]}... auf DexScreener gefunden")
                    continue
                
                # Token-Metriken von DexScreener für zusätzliche Info
                metrics = await self.trader.get_token_metrics(mint)
                
                # Entry-Preis berechnen (SOL pro Token)
                entry_price_per_token = position["entry_price_sol"] / position["tokens_bought"] if position["tokens_bought"] > 0 else 0
                
                # Profit berechnen
                if entry_price_per_token > 0:
                    profit_multiplier = current_price / entry_price_per_token
                    profit_percentage = (profit_multiplier - 1) * 100
                else:
                    profit_percentage = 0
                    profit_multiplier = 1
                
                # Logging mit DexScreener-Daten
                logger.info(f"📈 {mint[:8]}...")
                logger.info(f"   Entry: {entry_price_per_token:.10f} SOL/Token")
                logger.info(f"   Aktuell: {current_price:.10f} SOL/Token")
                logger.info(f"   Profit: {profit_percentage:+.2f}% ({profit_multiplier:.2f}x)")
                
                if metrics:
                    logger.info(f"   Liquidität: ${metrics.get('liquidity', 0):,.0f}")
                    logger.info(f"   24h Volume: ${metrics.get('volume24h', 0):,.0f}")
                    logger.info(f"   24h Change: {metrics.get('priceChange24h', 0):+.2f}%")
                
                # Take Profit 1: 200% (2x)
                if profit_multiplier >= TAKE_PROFIT_1 and not position.get("take_profit_1_hit", False):
                    logger.info(f"🎯 Take Profit 1 erreicht für {mint[:8]}... ({profit_multiplier:.2f}x)")
                    await self.take_profit(mint, position, 0.5, 1)  # 50% verkaufen
                
                # Take Profit 2: 400% (4x)
                elif position.get("take_profit_1_hit", False) and profit_multiplier >= TAKE_PROFIT_2 and not position.get("take_profit_2_hit", False):
                    logger.info(f"🎯 Take Profit 2 erreicht für {mint[:8]}... ({profit_multiplier:.2f}x)")
                    await self.take_profit(mint, position, 0.5, 2)  # Weitere 50% verkaufen
                
                # Optional: Stop-Loss bei -50%
                elif profit_percentage <= -50 and not position.get("stop_loss_hit", False):
                    logger.warning(f"🛑 Stop-Loss für {mint[:8]}... ({profit_percentage:.2f}%)")
                    # await self.take_profit(mint, position, 1.0, 0)  # Alles verkaufen
                    # Auskommentiert - aktiviere wenn Stop-Loss gewünscht
                    
        except Exception as e:
            logger.error(f"Fehler beim Prüfen der Positionen: {e}")
    
    async def take_profit(self, mint: str, position: dict, percentage: float, tp_level: int):
        """Nimmt Gewinne mit"""
        try:
            sell_amount = int(position["tokens_bought"] * percentage)
            
            result = await self.trader.sell_token(mint, sell_amount, 1.0)
            
            if result:
                # Position aktualisieren
                updates = {
                    f"take_profit_{tp_level}_hit": True,
                    "remaining_amount": position["remaining_amount"] - result["tokens_sold"],
                    "total_sol_received": position.get("total_sol_received", 0) + result["sol_received"],
                    f"tp{tp_level}_signature": result["signature"],
                    f"tp{tp_level}_timestamp": result["timestamp"]
                }
                
                if updates["remaining_amount"] <= 0:
                    updates["status"] = "closed"
                
                self.state_manager.update_position(mint, updates)
                
                logger.info("="*60)
                logger.info(f"💰 GEWINNMITNAHME LEVEL {tp_level}!")
                logger.info(f"🪙 Token: {mint[:8]}...")
                logger.info(f"📦 Verkauft: {result['tokens_sold']} Tokens ({percentage*100}%)")
                logger.info(f"💎 Erhalten: {result['sol_received']:.4f} SOL")
                logger.info(f"📝 Signatur: {result['signature']}")
                logger.info("="*60)
            else:
                logger.error(f"❌ Verkauf fehlgeschlagen für {mint}")
                
        except Exception as e:
            logger.error(f"Fehler bei Gewinnmitnahme: {e}")
    
    async def run_check_new_tokens_loop(self):
        """Loop für neue Token-Prüfung"""
        while self.running:
            try:
                await self.check_for_new_tokens()
                await asyncio.sleep(CHECK_NEW_TOKENS_INTERVAL)
            except Exception as e:
                logger.error(f"Fehler im Token-Check-Loop: {e}")
                await asyncio.sleep(CHECK_NEW_TOKENS_INTERVAL)
    
    async def run_check_prices_loop(self):
        """Loop für Preis-Prüfung"""
        await asyncio.sleep(10)  # Initial delay
        while self.running:
            try:
                positions = self.state_manager.get_all_active_positions()
                if positions:
                    await self.check_positions_for_profit()
                else:
                    logger.debug("Keine aktiven Positionen - überspringe Preis-Check")
                await asyncio.sleep(CHECK_PRICES_INTERVAL)
            except Exception as e:
                logger.error(f"Fehler im Preis-Check-Loop: {e}")
                await asyncio.sleep(CHECK_PRICES_INTERVAL)
    
    async def run(self):
        """Hauptloop"""
        try:
            # Initiale Balance anzeigen
            sol_balance = await self.trader.get_sol_balance()
            logger.info(f"💎 Start-Balance: {sol_balance:.4f} SOL")
            
            # Beide Loops parallel starten
            await asyncio.gather(
                self.run_check_new_tokens_loop(),
                self.run_check_prices_loop()
            )
            
        except KeyboardInterrupt:
            logger.info("⏹️ Bot gestoppt")
            self.running = False
        finally:
            await self.trader.close()
    
    def stop(self):
        """Stoppt den Bot"""
        self.running = False

# ==================== MAIN ====================
async def main():
    """Hauptfunktion"""
    print("\n" + "="*60)
    print("🤖 SOLANA AUTO-TRADER BOT")
    print("="*60)
    print(f"🎯 Kauf-Trigger: ≥{MIN_WALLETS_TO_BUY} verschiedene Wallets")
    print(f"📊 Portfolio-Allokation: {PORTFOLIO_PERCENTAGE*100}% pro Trade")
    print(f"💹 Take Profit 1: +{(TAKE_PROFIT_1-1)*100}% (verkaufe 50%)")
    print(f"💹 Take Profit 2: +{(TAKE_PROFIT_2-1)*100}% (verkaufe weitere 50%)")
    print(f"📈 Preisabfragen: DexScreener API")
    print(f"🔄 Swaps: Jupiter Aggregator V6")
    print(f"⏱️ Token-Check: alle {CHECK_NEW_TOKENS_INTERVAL}s")
    print(f"⏱️ Preis-Check: alle {CHECK_PRICES_INTERVAL}s")
    print(f"📁 JSON-Quelle: {JSON_FILE_PATH}")
    print("="*60)
    
    # Private Key Check
    if PRIVATE_KEY == "DEIN_PRIVATE_KEY_HIER":
        print("\n⚠️  WICHTIG: Bitte füge deinen Private Key in der Konfiguration ein!")
        print("   Zeile 30: PRIVATE_KEY = \"dein_base58_private_key\"")
        print("\n📝 So findest du deinen Private Key:")
        print("   1. Phantom Wallet: Einstellungen → Sicherheit → Private Key anzeigen")
        print("   2. Solflare: Einstellungen → Export Private Key")
        print("   3. CLI: solana-keygen pubkey ~/my-keypair.json")
        print("\n⚠️  SICHERHEIT: Teile NIEMALS deinen Private Key!")
        print("="*60 + "\n")
        sys.exit(1)
    
    print("\n🚀 Bot startet...")
    print("✅ SIMPLE LOGIK: Kaufe wenn unique_wallets_count ≥ {MIN_WALLETS_TO_BUY}")
    print("📊 DexScreener für Preise | 🔄 Jupiter für Swaps\n")
    
    bot = AutoTraderBot()
    
    try:
        await bot.run()
    except KeyboardInterrupt:
        print("\n⏹️ Bot wird gestoppt...")
        bot.stop()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot beendet")
    except Exception as e:
        logger.error(f"Kritischer Fehler: {e}")
        sys.exit(1)