#!/usr/bin/env python3
"""
Whale Storage
=============
Storage for whale portfolio tracking data.

Tables:
- whale_addresses: Master list of tracked whales with tier assignment
- vip_addresses: Hand-picked whales for priority tracking
- portfolio_snapshots: Per-cycle portfolio summaries (cadence by tier)
- perp_snapshots: Per-cycle perp position details, one row per coin
- spot_snapshots: Per-cycle spot balance details
- vault_snapshots: Per-cycle vault holding details
- perp_account_snapshots: Per-address account equity (mainnet + HIP-3)
"""
import logging
from datetime import datetime
from typing import Dict, List, Optional, Set

from .base import BaseStorage


logger = logging.getLogger(__name__)

# Tier fetch frequencies (in cycles, 1 cycle = 1 minute)
TIER_FREQUENCIES = {
    'vip': 1,  # Every cycle
    1: 1,  # Every cycle
    2: 5,  # Every 5 cycles
    3: 15,  # Every 15 cycles
    4: 30,  # Every 30 cycles
    5: 60,  # Every 60 cycles
}


class WhaleStorage(BaseStorage):
    """Storage for whale portfolio tracking data."""

    def _create_tables(self):
        """Create whale tracking tables."""

        # VIP addresses - hand-picked whales for priority tracking
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS vip_addresses (
                address TEXT PRIMARY KEY,
                nickname TEXT,
                notes TEXT,
                added_date TEXT NOT NULL
            )
        """)

        # Whale addresses - master list of tracked whales with tier
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS whale_addresses (
                address TEXT PRIMARY KEY,
                first_seen TEXT NOT NULL,
                last_updated TEXT,
                is_active INTEGER DEFAULT 1,
                tier INTEGER DEFAULT NULL,
                tier_position INTEGER DEFAULT NULL,
                position_value REAL DEFAULT 0,
                tier_perp_amount INTEGER DEFAULT NULL,
                raw_usd_value REAL DEFAULT 0,
                tier_spot INTEGER DEFAULT NULL,
                spot_value REAL DEFAULT 0,
                has_hip3 INTEGER DEFAULT 0,
                pending_deactivation TEXT DEFAULT NULL,
                last_tier_update TEXT
            )
        """)

        # Portfolio snapshots - hourly summary per address
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                snapshot_time TEXT NOT NULL,
                total_portfolio_value REAL,
                perp_value REAL,
                spot_value REAL,
                vault_value REAL,
                margin_used REAL,
                leverage_ratio REAL,
                num_positions INTEGER
            )
        """)

        # Perp snapshots - position details per snapshot
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS perp_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                snapshot_time TEXT NOT NULL,
                coin TEXT NOT NULL,
                size REAL,
                side TEXT,
                entry_price REAL,
                liquidation_price REAL,
                leverage REAL,
                margin_used REAL,
                unrealized_pnl REAL,
                cum_funding_all_time REAL,
                margin_mode TEXT
            )
        """)

        # Spot snapshots - spot balances per snapshot
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS spot_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                snapshot_time TEXT NOT NULL,
                coin TEXT NOT NULL,
                amount REAL,
                value REAL,
                price REAL
            )
        """)

        # Vault snapshots - vault holdings per snapshot
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS vault_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                snapshot_time TEXT NOT NULL,
                vault_address TEXT,
                value REAL
            )
        """)

        # Perp account snapshots - per-address equity for tier_perp_amount
        # (Per-address shape, not per-coin. HIP-3 columns filled for VIP, T1,
        #  and any wallet with has_hip3=1; NULL otherwise.)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS perp_account_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                snapshot_time TEXT NOT NULL,
                account_value REAL,
                total_raw_usd REAL,
                total_margin_used REAL,
                total_ntl_pos REAL,
                withdrawable REAL,
                hip3_account_value REAL,
                hip3_total_raw_usd REAL,
                hip3_total_margin_used REAL,
                hip3_total_ntl_pos REAL,
                hip3_withdrawable REAL,
                hip3_dexes TEXT,
                total_account_value REAL,
                total_raw_usd_all REAL,
                cross_maintenance_margin_used REAL,
                hip3_cross_maintenance_margin_used REAL
            )
        """)

        # Whale lifecycle events - append-only log of activate/deactivate
        # transitions. One row per event, never updated. Values are captured
        # AT the event because _deactivate_address zeroes them immediately
        # after, so this is the only record of a wallet's size when it fell out.
        self.cursor.execute("""
                    CREATE TABLE IF NOT EXISTS whale_lifecycle_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        address TEXT NOT NULL,
                        event_time TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        source TEXT NOT NULL,
                        tier INTEGER,
                        prev_tier INTEGER,
                        position_value REAL,
                        raw_usd_value REAL,
                        spot_value REAL
            )
        """)

        self.conn.commit()

        # Migration: ensure has_hip3 exists on pre-existing DBs (idempotent).
        self._migrate_has_hip3()

        # Migration: ensure pending_deactivation exists (idempotent).
        self._migrate_pending_deactivation()

        # Migration: ensure cum_funding_all_time exists (idempotent).
        self._migrate_cum_funding()

        # Migration: ensure margin_mode exists (idempotent).
        self._migrate_margin_mode()

        # Migration: ensure cross-maintenance margin columns exist (idempotent).
        self._migrate_cross_maintenance_margin()

        # Migration: ensure whale_lifecycle_events exists (idempotent).
        self._migrate_lifecycle_events()

        self._migrate_prev_tier()

    def _migrate_pending_deactivation(self):
        """Add pending_deactivation column to existing DBs. Idempotent.

        Two-strike deactivation guard: a refresh that finds a whale with no
        qualifying axis sets this timestamp (strike one) instead of killing it,
        and a targeted verify fetch runs before the next refresh. Only a whale
        still unqualified on the FOLLOWING refresh (strike two) is deactivated.
        Cleared whenever any axis qualifies the whale, and on deactivation."""
        self.cursor.execute("PRAGMA table_info(whale_addresses)")
        cols = {row[1] for row in self.cursor.fetchall()}
        if "pending_deactivation" not in cols:
            self.cursor.execute(
                "ALTER TABLE whale_addresses ADD COLUMN pending_deactivation TEXT DEFAULT NULL"
            )
            self.conn.commit()
            logger.info("Migration: added pending_deactivation column to whale_addresses")

    def _migrate_cum_funding(self):
        """Add cum_funding_all_time to perp_snapshots. Idempotent.

        Cumulative funding on this position since the wallet first opened
        the coin, from clearinghouseState cumFunding.allTime.

        NEGATIVE = funding RECEIVED, positive = funding PAID.

        It is an ODOMETER, not a per-interval value: the absolute number
        includes accrual from before this row was collected. Take deltas
        between consecutive snapshots for funding in an interval."""
        self.cursor.execute("PRAGMA table_info(perp_snapshots)")
        cols = {row[1] for row in self.cursor.fetchall()}
        if "cum_funding_all_time" not in cols:
            self.cursor.execute(
                "ALTER TABLE perp_snapshots ADD COLUMN cum_funding_all_time REAL"
            )
            self.conn.commit()
            logger.info("Migration: added cum_funding_all_time to perp_snapshots")

    def _migrate_margin_mode(self):
        """Add margin_mode to perp_snapshots. Idempotent.

        Ground truth from clearinghouseState leverage.type — 'cross' or
        'isolated'. Supersedes the liquidation-distance heuristic
        (dist = |liq - entry| / entry > 2) used before this column existed.
        NULL on rows written before deploy, and on any row where the API
        omitted the field."""
        self.cursor.execute("PRAGMA table_info(perp_snapshots)")
        cols = {row[1] for row in self.cursor.fetchall()}
        if "margin_mode" not in cols:
            self.cursor.execute(
                "ALTER TABLE perp_snapshots ADD COLUMN margin_mode TEXT"
            )
            self.conn.commit()
            logger.info("Migration: added margin_mode to perp_snapshots")

    def _migrate_cross_maintenance_margin(self):
        """Add cross-maintenance margin columns to perp_account_snapshots. Idempotent.

        From clearinghouseState top-level `crossMaintenanceMarginUsed` — NOT a
        member of marginSummary. Maintenance margin is the level at which
        liquidation actually triggers; every other margin figure stored here is
        INITIAL margin, i.e. the requirement at order time.

        CROSS ONLY, by construction. Isolated positions are ring-fenced and are
        not included. For those, perp_snapshots.liquidation_price is exact and
        per-position — this column fills the cross case, where the per-position
        liq price is whole-account-conditional or comes back 0.0.

        Each column is checked separately so a half-applied migration heals.
        NULL on rows written before deploy."""
        self.cursor.execute("PRAGMA table_info(perp_account_snapshots)")
        cols = {row[1] for row in self.cursor.fetchall()}

        if "cross_maintenance_margin_used" not in cols:
            self.cursor.execute(
                "ALTER TABLE perp_account_snapshots "
                "ADD COLUMN cross_maintenance_margin_used REAL"
            )
            self.conn.commit()
            logger.info(
                "Migration: added cross_maintenance_margin_used to perp_account_snapshots"
            )

        if "hip3_cross_maintenance_margin_used" not in cols:
            self.cursor.execute(
                "ALTER TABLE perp_account_snapshots "
                "ADD COLUMN hip3_cross_maintenance_margin_used REAL"
            )
            self.conn.commit()
            logger.info(
                "Migration: added hip3_cross_maintenance_margin_used to perp_account_snapshots"
            )

    def _migrate_lifecycle_events(self):
        """Create whale_lifecycle_events on pre-existing DBs. Idempotent.

        Append-only transition log. Exists because the reactivation churn
        loop was only visible in logs, which rotate after three days —
        too short to compute a stable "reactivated on N of the last M days"
        selection rule.
        """
        self.cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='whale_lifecycle_events'"
        )
        if self.cursor.fetchone() is None:
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS whale_lifecycle_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    address TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    tier INTEGER,
                    prev_tier INTEGER,
                    position_value REAL,
                    raw_usd_value REAL,
                    spot_value REAL
                )
            """)
            self.conn.commit()
            logger.info("Migration: created whale_lifecycle_events table")

    def _migrate_prev_tier(self):
        """Add prev_tier to whale_lifecycle_events. Idempotent.

        The tier a wallet held BEFORE this event. Populated only on
        'tier_change' rows; NULL on activate/tier_grant/deactivate, where
        the prior tier is either absent by definition or already in `tier`.
        Direction is derived, not stored: prev_tier > tier is a promotion
        (lower number = higher tier), prev_tier < tier a demotion."""
        self.cursor.execute("PRAGMA table_info(whale_lifecycle_events)")
        cols = {row[1] for row in self.cursor.fetchall()}
        if "prev_tier" not in cols:
            self.cursor.execute(
                "ALTER TABLE whale_lifecycle_events ADD COLUMN prev_tier INTEGER"
            )
            self.conn.commit()
            logger.info("Migration: added prev_tier to whale_lifecycle_events")

    def _create_indexes(self):
        """Create whale tracking indexes."""
        indexes = [
            # VIP indexes
            "CREATE INDEX IF NOT EXISTS idx_vip_addresses_nickname ON vip_addresses(nickname)",

            # Whale address indexes
            "CREATE INDEX IF NOT EXISTS idx_whale_addresses_active ON whale_addresses(is_active)",
            "CREATE INDEX IF NOT EXISTS idx_whale_addresses_tier ON whale_addresses(tier)",
            "CREATE INDEX IF NOT EXISTS idx_whale_addresses_active_tier ON whale_addresses(is_active, tier)",

            # Portfolio indexes
            "CREATE INDEX IF NOT EXISTS idx_portfolio_time ON portfolio_snapshots(snapshot_time)",
            "CREATE INDEX IF NOT EXISTS idx_portfolio_address ON portfolio_snapshots(address)",
            "CREATE INDEX IF NOT EXISTS idx_portfolio_address_time ON portfolio_snapshots(address, snapshot_time)",

            # Perp indexes
            "CREATE INDEX IF NOT EXISTS idx_perp_time ON perp_snapshots(snapshot_time)",
            # dropped 2026-12-13, redundant with idx_perp_address_time: "CREATE INDEX IF NOT EXISTS idx_perp_address ON perp_snapshots(address)",
            "CREATE INDEX IF NOT EXISTS idx_perp_coin ON perp_snapshots(coin)",
            "CREATE INDEX IF NOT EXISTS idx_perp_address_time ON perp_snapshots(address, snapshot_time)",

            # Spot indexes
            "CREATE INDEX IF NOT EXISTS idx_spot_time ON spot_snapshots(snapshot_time)",
            "CREATE INDEX IF NOT EXISTS idx_spot_address ON spot_snapshots(address)",
            "CREATE INDEX IF NOT EXISTS idx_spot_coin ON spot_snapshots(coin)",
            "CREATE INDEX IF NOT EXISTS idx_spot_address_time ON spot_snapshots(address, snapshot_time)",

            # Vault indexes
            "CREATE INDEX IF NOT EXISTS idx_vault_time ON vault_snapshots(snapshot_time)",
            "CREATE INDEX IF NOT EXISTS idx_vault_address ON vault_snapshots(address)",
            "CREATE INDEX IF NOT EXISTS idx_vault_address_time ON vault_snapshots(address, snapshot_time)",

            # Perp account indexes
            "CREATE INDEX IF NOT EXISTS idx_perp_account_time ON perp_account_snapshots(snapshot_time)",
            "CREATE INDEX IF NOT EXISTS idx_perp_account_address ON perp_account_snapshots(address)",
            "CREATE INDEX IF NOT EXISTS idx_perp_account_address_time ON perp_account_snapshots(address, snapshot_time)",

            # Lifecycle event indexes
            "CREATE INDEX IF NOT EXISTS idx_lifecycle_address ON whale_lifecycle_events(address)",
            "CREATE INDEX IF NOT EXISTS idx_lifecycle_time ON whale_lifecycle_events(event_time)",
            "CREATE INDEX IF NOT EXISTS idx_lifecycle_addr_time ON whale_lifecycle_events(address, event_time)",
        ]
        self._execute_index_list(indexes)

    def _migrate_has_hip3(self):
        """Add has_hip3 column to existing DBs. Idempotent — safe to run every startup."""
        self.cursor.execute("PRAGMA table_info(whale_addresses)")
        cols = {row[1] for row in self.cursor.fetchall()}
        if "has_hip3" not in cols:
            self.cursor.execute(
                "ALTER TABLE whale_addresses ADD COLUMN has_hip3 INTEGER DEFAULT 0"
            )
            self.conn.commit()
            logger.info("Migration: added has_hip3 column to whale_addresses")

    def set_hip3_flag(self, address: str, value: int = 1):
        """Set has_hip3 flag for an address (1=known HIP-3 holder, 0=cleared)."""
        self.cursor.execute(
            "UPDATE whale_addresses SET has_hip3 = ? WHERE address = ?",
            (value, address),
        )
        self.conn.commit()

    def get_hip3_flagged_addresses(self) -> Set[str]:
        """Return set of addresses flagged as known HIP-3 holders (active only)."""
        self.cursor.execute(
            "SELECT address FROM whale_addresses WHERE has_hip3 = 1 AND is_active = 1"
        )
        return {row[0] for row in self.cursor.fetchall()}


    # =========================================================================
    # VIP ADDRESS METHODS
    # =========================================================================

    def add_vip_address(self, address: str, nickname: str = None, notes: str = None) -> bool:
        """
        Add an address to VIP list.

        Args:
            address: Wallet address
            nickname: Optional friendly name (e.g., "ETH Whale", "HYPE Degen")
            notes: Optional notes about this whale

        Returns:
            True if added, False if already exists
        """
        timestamp = datetime.now().isoformat()
        try:
            self.cursor.execute("""
                INSERT INTO vip_addresses (address, nickname, notes, added_date)
                VALUES (?, ?, ?, ?)
            """, (address, nickname, notes, timestamp))
            self.conn.commit()
            logger.info(f"Added VIP: {nickname or address[:10]}... ({address[:10]}...)")
            return True
        except Exception as e:
            logger.debug(f"VIP already exists or error: {e}")
            return False

    def remove_vip_address(self, address: str) -> bool:
        """
        Remove an address from VIP list.

        Args:
            address: Wallet address

        Returns:
            True if removed, False if not found
        """
        self.cursor.execute("DELETE FROM vip_addresses WHERE address = ?", (address,))
        self.conn.commit()
        removed = self.cursor.rowcount > 0
        if removed:
            logger.info(f"Removed VIP: {address[:10]}...")
        return removed

    def update_vip_address(self, address: str, nickname: str = None, notes: str = None) -> bool:
        """
        Update VIP address details.

        Args:
            address: Wallet address
            nickname: New nickname (None to keep existing)
            notes: New notes (None to keep existing)

        Returns:
            True if updated, False if not found
        """
        updates = []
        params = []

        if nickname is not None:
            updates.append("nickname = ?")
            params.append(nickname)

        if notes is not None:
            updates.append("notes = ?")
            params.append(notes)

        if not updates:
            return False

        params.append(address)
        query = f"UPDATE vip_addresses SET {', '.join(updates)} WHERE address = ?"

        self.cursor.execute(query, params)
        self.conn.commit()
        return self.cursor.rowcount > 0

    def get_vip_addresses(self) -> List[Dict]:
        """
        Get all VIP addresses with metadata.

        Returns:
            List of dicts with address, nickname, notes, added_date
        """
        self.cursor.execute("""
            SELECT address, nickname, notes, added_date
            FROM vip_addresses
            ORDER BY added_date DESC
        """)
        return [dict(row) for row in self.cursor.fetchall()]

    def get_vip_address_list(self) -> List[str]:
        """
        Get just the VIP addresses (no metadata).

        Returns:
            List of address strings
        """
        self.cursor.execute("SELECT address FROM vip_addresses")
        return [row[0] for row in self.cursor.fetchall()]

    def is_vip(self, address: str) -> bool:
        """Check if an address is in the VIP list."""
        self.cursor.execute("SELECT 1 FROM vip_addresses WHERE address = ?", (address,))
        return self.cursor.fetchone() is not None

    def get_vip_count(self) -> int:
        """Get count of VIP addresses."""
        self.cursor.execute("SELECT COUNT(*) FROM vip_addresses")
        return self.cursor.fetchone()[0]

    # =========================================================================
    # TIER MANAGEMENT METHODS
    # =========================================================================

    def get_addresses_by_tier(self, tier: int) -> List[str]:
        """
        Get all addresses in a specific tier.

        Args:
            tier: Tier number (1-5)

        Returns:
            List of addresses
        """
        self.cursor.execute("""
            SELECT address FROM whale_addresses
            WHERE tier = ? AND is_active = 1
            ORDER BY position_value DESC
        """, (tier,))
        return [row[0] for row in self.cursor.fetchall()]

    def get_addresses_by_tiers(self, tiers: List[int]) -> List[str]:
        """
        Get all addresses in multiple tiers.

        Args:
            tiers: List of tier numbers

        Returns:
            List of addresses
        """
        placeholders = ','.join('?' * len(tiers))
        self.cursor.execute(f"""
            SELECT address FROM whale_addresses
            WHERE tier IN ({placeholders}) AND is_active = 1
            ORDER BY tier ASC, position_value DESC
        """, tiers)
        return [row[0] for row in self.cursor.fetchall()]

    def get_addresses_for_cycle(self, cycle_number: int) -> Dict[str, List[str]]:
        """
        Get addresses to fetch for a given cycle number.

        Logic:
        - VIP + Tier 1: Every cycle
        - Tier 2: Every 5 cycles (cycle % 5 == 0)
        - Tier 3: Every 15 cycles (cycle % 15 == 0)
        - Tier 4: Every 30 cycles (cycle % 30 == 0)
        - Tier 5: Every 60 cycles (cycle % 60 == 0)

        Args:
            cycle_number: Current cycle (1-based, wraps at 60)

        Returns:
            Dict with 'vip', 'tier1', 'tier2', etc. keys and address lists
        """
        result = {
            'vip': self.get_vip_address_list(),
            'tier1': self.get_addresses_by_tier(1),
            'tier2': [],
            'tier3': [],
            'tier4': [],
            'tier5': [],
        }

        # Normalize cycle to 1-60 range
        cycle = ((cycle_number - 1) % 60) + 1

        if cycle % TIER_FREQUENCIES[2] == 0:
            result['tier2'] = self.get_addresses_by_tier(2)

        if cycle % TIER_FREQUENCIES[3] == 0:
            result['tier3'] = self.get_addresses_by_tier(3)

        if cycle % TIER_FREQUENCIES[4] == 0:
            result['tier4'] = self.get_addresses_by_tier(4)

        if cycle % TIER_FREQUENCIES[5] == 0:
            result['tier5'] = self.get_addresses_by_tier(5)

        return result

    def get_all_addresses_for_cycle(self, cycle_number: int) -> List[str]:
        """
        Get flat list of all unique addresses to fetch for a cycle.

        Args:
            cycle_number: Current cycle number

        Returns:
            Deduplicated list of addresses
        """
        by_tier = self.get_addresses_for_cycle(cycle_number)

        # Combine all, VIP first, then by tier
        all_addresses = []
        seen = set()

        for key in ['vip', 'tier1', 'tier2', 'tier3', 'tier4', 'tier5']:
            for addr in by_tier.get(key, []):
                if addr not in seen:
                    all_addresses.append(addr)
                    seen.add(addr)

        return all_addresses

    def get_tier_stats(self) -> Dict:
        """
        Get statistics about tier distribution.

        Returns:
            Dict with counts per tier
        """
        stats = {'vip': self.get_vip_count()}

        self.cursor.execute("""
            SELECT tier, COUNT(*) as count, SUM(position_value) as total_value
            FROM whale_addresses
            WHERE is_active = 1 AND tier IS NOT NULL
            GROUP BY tier
            ORDER BY tier
        """)

        for row in self.cursor.fetchall():
            stats[f'tier{row["tier"]}'] = {
                'count': row['count'],
                'total_value': row['total_value']
            }

        return stats

    # =========================================================================
    # WHALE ADDRESS METHODS (legacy compatibility + updates)
    # =========================================================================

    def add_whale_address(self, address: str) -> bool:
        """
        Add a new whale address to track.

        Args:
            address: Wallet address

        Returns:
            True if added, False if already exists
        """
        timestamp = datetime.now().isoformat()
        try:
            self.cursor.execute("""
                INSERT INTO whale_addresses (address, first_seen, last_updated, is_active)
                VALUES (?, ?, ?, 1)
            """, (address, timestamp, timestamp))
            self.conn.commit()
            logger.debug(f"Added whale address: {address[:10]}...")
            return True
        except Exception:
            return False

    def update_whale_status(self, address: str, is_active: bool):
        """
        Update whale active status (above/below threshold).

        When deactivating (is_active=False), tier columns are cleared to
        match the semantics of tier_manager._deactivate_address. This
        prevents zombie rows where is_active=0 but stale tier data persists.

        When activating (is_active=True), tier columns are left alone.
        The next tier refresh assigns a tier ONLY if the wallet ranks
        inside AXIS_CAPS on some axis. A wallet that clears the T5
        threshold but ranks past the cap stays tier-NULL and is swept
        by the cap-out path — see tier_manager. This is the reactivation
        churn loop; is_active=1 does not imply the wallet will be tiered.

        Args:
            address: Wallet address
            is_active: True if above threshold, False if below
        """
        timestamp = datetime.now().isoformat()

        if is_active:
            # Re-activating — just flip the flag. Tier refresh will repopulate.
            self.cursor.execute("""
                UPDATE whale_addresses
                SET is_active = 1, last_updated = ?
                WHERE address = ?
            """, (timestamp, address))
        else:
            # Deactivating — clear tier columns to avoid stale zombie rows.
            self.cursor.execute("""
                UPDATE whale_addresses
                SET is_active = 0,
                    tier = NULL,
                    tier_position = NULL,
                    tier_perp_amount = NULL,
                    tier_spot = NULL,
                    position_value = 0,
                    raw_usd_value = 0,
                    spot_value = 0,
                    pending_deactivation = NULL,
                    last_updated = ?
                WHERE address = ?
            """, (timestamp, address))

        self.conn.commit()

    def get_active_whale_addresses(self) -> List[str]:
        """Get all active whale addresses (above threshold)."""
        self.cursor.execute("""
            SELECT address FROM whale_addresses
            WHERE is_active = 1
            ORDER BY address
        """)
        return [row[0] for row in self.cursor.fetchall()]

    def get_all_whale_addresses(self) -> List[Dict]:
        """Get all whale addresses with metadata."""
        self.cursor.execute("""
            SELECT * FROM whale_addresses
            ORDER BY last_updated DESC
        """)
        return [dict(row) for row in self.cursor.fetchall()]

    def get_whale_count(self, active_only: bool = True) -> int:
        """Get count of whale addresses."""
        if active_only:
            self.cursor.execute("SELECT COUNT(*) FROM whale_addresses WHERE is_active = 1")
        else:
            self.cursor.execute("SELECT COUNT(*) FROM whale_addresses")
        return self.cursor.fetchone()[0]

    # =========================================================================
    # SNAPSHOT SAVE METHODS
    # =========================================================================

    def save_whale_snapshot(
            self,
            address: str,
            snapshot_time: str,
            portfolio_data: Dict,
            positions: List[Dict],
            spot_balances: List[Dict],
            vaults: List[Dict]
    ):
        """
        Save a complete hourly snapshot for a whale.

        Args:
            address: Wallet address
            snapshot_time: ISO timestamp for this snapshot
            portfolio_data: Dict with total_portfolio_value, perp_value, etc.
            positions: List of perp position dicts
            spot_balances: List of spot balance dicts
            vaults: List of vault holding dicts
        """
        try:
            # 1. Save portfolio summary
            self.cursor.execute("""
                INSERT INTO portfolio_snapshots (
                    address, snapshot_time, total_portfolio_value,
                    perp_value, spot_value, vault_value,
                    margin_used, leverage_ratio, num_positions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                address,
                snapshot_time,
                portfolio_data.get('total_portfolio_value', 0),
                portfolio_data.get('perp_value', 0),
                portfolio_data.get('spot_value', 0),
                portfolio_data.get('vault_value', 0),
                portfolio_data.get('margin_used', 0),
                portfolio_data.get('leverage_ratio', 0),
                portfolio_data.get('num_positions', 0),
            ))

            # 2. Save perp positions
            for pos in positions:
                self.cursor.execute("""
                    INSERT INTO perp_snapshots (
                        address, snapshot_time, coin, size, side,
                        entry_price, liquidation_price, leverage,
                        margin_used, unrealized_pnl, cum_funding_all_time,
                        margin_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    address,
                    snapshot_time,
                    pos.get('coin', ''),
                    pos.get('size', 0),
                    pos.get('side', ''),
                    pos.get('entry_price', 0),
                    pos.get('liquidation_price', 0),
                    pos.get('leverage', 0),
                    pos.get('margin_used', 0),
                    pos.get('unrealized_pnl', 0),
                    pos.get('cum_funding_all_time'),
                    pos.get('margin_mode'),
                ))

            # 3. Save spot balances
            for bal in spot_balances:
                self.cursor.execute("""
                    INSERT INTO spot_snapshots (
                        address, snapshot_time, coin, amount, value, price
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    address,
                    snapshot_time,
                    bal.get('coin', ''),
                    bal.get('amount', 0),
                    bal.get('value', 0),
                    bal.get('price'),
                ))

            # 4. Save vault holdings
            for vault in vaults:
                self.cursor.execute("""
                    INSERT INTO vault_snapshots (
                        address, snapshot_time, vault_address, value
                    ) VALUES (?, ?, ?, ?)
                """, (
                    address,
                    snapshot_time,
                    vault.get('vault_address', ''),
                    vault.get('value', 0),
                ))

            # Update whale last_updated
            self.cursor.execute("""
                UPDATE whale_addresses
                SET last_updated = ?
                WHERE address = ?
            """, (snapshot_time, address))

            self.conn.commit()
            logger.debug(f"Saved snapshot for {address[:10]}... at {snapshot_time}")

        except Exception as e:
            logger.error(f"Error saving whale snapshot for {address}: {e}")
            self.conn.rollback()
            raise

    def record_lifecycle_event(
            self,
            address: str,
            event_type: str,
            source: str,
            tier: Optional[int] = None,
            prev_tier: Optional[int] = None,
            position_value: Optional[float] = None,
            raw_usd_value: Optional[float] = None,
            spot_value: Optional[float] = None,
    ):
        """Append one activate/deactivate transition. Never raises.

        Does NOT commit — the caller owns the transaction. tier_manager
        batches a whole refresh into one commit at the end, and
        _deactivate_address needs this row and the zeroing UPDATE to land
        together. A commit here would split both.

        Callers that commit as a side effect (update_whale_status) must
        call this BEFORE that commit, not after.

        Instrumentation must not be able to break collection, so a failure
        here is logged and swallowed rather than propagated.
        """
        try:
            self.cursor.execute("""
                INSERT INTO whale_lifecycle_events (
                    address, event_time, event_type, source,
                    tier, prev_tier, position_value, raw_usd_value, spot_value
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                address, datetime.now().isoformat(), event_type, source,
                tier, prev_tier, position_value, raw_usd_value, spot_value,
            ))
        except Exception as e:
            logger.warning(f"Failed to record lifecycle event for {address[:10]}...: {e}")

    def save_perp_snapshots_batch(self, snapshot_time: str, positions: List[Dict]):
        """
        Bulk insert perp positions for a single cycle.

        whale_state_collector is the sole writer. LiquidationTracker is a
        pure analyzer and does not write here.

        Args:
            snapshot_time: ISO timestamp shared by all rows in this batch
            positions: List of position dicts with keys:
            address, coin, side, size (abs), entry_price, liq_price,
            leverage, margin_used, unrealized_pnl, cum_funding_all_time, margin_mode
        """
        if not positions:
            return

        try:
            rows = []
            for p in positions:
                # Position dicts arrive with abs(size).
                # Sign it for consistency with TWAP-path writes (LONG positive,
                # SHORT negative).
                size = p.get('size', 0)
                side = p.get('side', '')
                if side == 'SHORT' and size > 0:
                    size = -size

                rows.append((
                    p.get('address', ''),
                    snapshot_time,
                    p.get('coin', ''),
                    size,
                    side,
                    p.get('entry_price', 0),
                    p.get('liq_price', 0),
                    p.get('leverage', 0),
                    p.get('margin_used', 0),
                    p.get('unrealized_pnl', 0),
                    p.get('cum_funding_all_time'),
                    p.get('margin_mode'),
                ))

            self.cursor.executemany("""
                INSERT INTO perp_snapshots (
                    address, snapshot_time, coin, size, side,
                    entry_price, liquidation_price, leverage,
                    margin_used, unrealized_pnl, cum_funding_all_time,
                    margin_mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, rows)
            self.conn.commit()
            logger.debug(f"Bulk-saved {len(rows)} perp snapshots at {snapshot_time}")

        except Exception as e:
            logger.error(f"Error in save_perp_snapshots_batch: {e}")
            self.conn.rollback()
            raise

    def save_perp_account_snapshot(
            self,
            address: str,
            snapshot_time: str,
            account_data: Dict
    ):
        """
        Save a single account-equity snapshot for an address.

        Pattern A signature (address as separate param), matching save_whale_snapshot.

        Args:
            address: Wallet address
            snapshot_time: ISO T-format timestamp
            account_data: Dict with keys:
                Mainnet (always present):
                    account_value, total_raw_usd, total_margin_used,
                    total_ntl_pos, withdrawable
                HIP-3 (optional, None when HIP-3 was not fetched for this address):
                    hip3_account_value, hip3_total_raw_usd,
                    hip3_total_margin_used, hip3_total_ntl_pos,
                    hip3_withdrawable, hip3_dexes
                Cross maintenance (optional):
                    cross_maintenance_margin_used,
                    hip3_cross_maintenance_margin_used
        """
        try:
            mainnet_av = account_data.get('account_value') or 0
            hip3_av = account_data.get('hip3_account_value') or 0
            total_av = mainnet_av + hip3_av

            mainnet_raw = account_data.get('total_raw_usd') or 0
            hip3_raw = account_data.get('hip3_total_raw_usd') or 0
            total_raw_all = mainnet_raw + hip3_raw

            self.cursor.execute("""
                INSERT INTO perp_account_snapshots (
                    address, snapshot_time,
                    account_value, total_raw_usd, total_margin_used,
                    total_ntl_pos, withdrawable,
                    hip3_account_value, hip3_total_raw_usd,
                    hip3_total_margin_used, hip3_total_ntl_pos,
                    hip3_withdrawable, hip3_dexes,
                    total_account_value, total_raw_usd_all,
                    cross_maintenance_margin_used,
                    hip3_cross_maintenance_margin_used
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                address, snapshot_time,
                account_data.get('account_value'),
                account_data.get('total_raw_usd'),
                account_data.get('total_margin_used'),
                account_data.get('total_ntl_pos'),
                account_data.get('withdrawable'),
                account_data.get('hip3_account_value'),
                account_data.get('hip3_total_raw_usd'),
                account_data.get('hip3_total_margin_used'),
                account_data.get('hip3_total_ntl_pos'),
                account_data.get('hip3_withdrawable'),
                account_data.get('hip3_dexes'),
                total_av,
                total_raw_all,
                account_data.get('cross_maintenance_margin_used'),
                account_data.get('hip3_cross_maintenance_margin_used'),
            ))
            self.conn.commit()
            logger.debug(f"Saved perp_account snapshot for {address[:10]}... at {snapshot_time}")

        except Exception as e:
            logger.error(f"Error saving perp_account snapshot for {address}: {e}")
            self.conn.rollback()
            raise

    def save_perp_account_snapshots_batch(
            self,
            snapshot_time: str,
            account_data_list: List[Dict]
    ):
        """
        Bulk insert account-equity snapshots for a single cycle.

        Pattern B signature (address inside each dict), matching save_perp_snapshots_batch.
        Used by the tier-stratified poller to write per-address equity in
        parallel with save_perp_snapshots_batch.

        Args:
            snapshot_time: ISO T-format timestamp shared by all rows
            account_data_list: List of dicts. Each dict must contain 'address'
                plus the same fields as save_perp_account_snapshot's account_data.
        """
        if not account_data_list:
            return

        try:
            rows = []
            for d in account_data_list:
                mainnet_av = d.get('account_value') or 0
                hip3_av = d.get('hip3_account_value') or 0
                total_av = mainnet_av + hip3_av

                mainnet_raw = d.get('total_raw_usd') or 0
                hip3_raw = d.get('hip3_total_raw_usd') or 0
                total_raw_all = mainnet_raw + hip3_raw

                rows.append((
                    d.get('address', ''),
                    snapshot_time,
                    d.get('account_value'),
                    d.get('total_raw_usd'),
                    d.get('total_margin_used'),
                    d.get('total_ntl_pos'),
                    d.get('withdrawable'),
                    d.get('hip3_account_value'),
                    d.get('hip3_total_raw_usd'),
                    d.get('hip3_total_margin_used'),
                    d.get('hip3_total_ntl_pos'),
                    d.get('hip3_withdrawable'),
                    d.get('hip3_dexes'),
                    total_av,
                    total_raw_all,
                    d.get('cross_maintenance_margin_used'),
                    d.get('hip3_cross_maintenance_margin_used'),
                ))

            self.cursor.executemany("""
                INSERT INTO perp_account_snapshots (
                    address, snapshot_time,
                    account_value, total_raw_usd, total_margin_used,
                    total_ntl_pos, withdrawable,
                    hip3_account_value, hip3_total_raw_usd,
                    hip3_total_margin_used, hip3_total_ntl_pos,
                    hip3_withdrawable, hip3_dexes,
                    total_account_value, total_raw_usd_all,
                    cross_maintenance_margin_used,
                    hip3_cross_maintenance_margin_used
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, rows)
            self.conn.commit()
            logger.debug(f"Bulk-saved {len(rows)} perp_account snapshots at {snapshot_time}")

        except Exception as e:
            logger.error(f"Error in save_perp_account_snapshots_batch: {e}")
            self.conn.rollback()
            raise

    # =========================================================================
    # SNAPSHOT QUERY METHODS
    # =========================================================================

    def get_portfolio_history(
            self,
            address: str,
            start_time: str = None,
            end_time: str = None,
            limit: int = 168  # 1 week of hourly snapshots
    ) -> List[Dict]:
        """
        Get portfolio snapshot history for an address.

        Args:
            address: Wallet address
            start_time: Optional start timestamp
            end_time: Optional end timestamp
            limit: Max results (default 168 = 1 week hourly)

        Returns:
            List of portfolio snapshots
        """
        query = "SELECT * FROM portfolio_snapshots WHERE address = ?"
        params = [address]

        if start_time:
            query += " AND snapshot_time >= ?"
            params.append(start_time)

        if end_time:
            query += " AND snapshot_time <= ?"
            params.append(end_time)

        query += " ORDER BY snapshot_time DESC LIMIT ?"
        params.append(limit)

        self.cursor.execute(query, params)
        return [dict(row) for row in self.cursor.fetchall()]

    def get_positions_at_time(self, address: str, snapshot_time: str) -> List[Dict]:
        """Get perp positions for an address at a specific snapshot time."""
        self.cursor.execute("""
            SELECT * FROM perp_snapshots
            WHERE address = ? AND snapshot_time = ?
            ORDER BY ABS(size) DESC
        """, (address, snapshot_time))
        return [dict(row) for row in self.cursor.fetchall()]

    def get_spot_at_time(self, address: str, snapshot_time: str) -> List[Dict]:
        """Get spot balances for an address at a specific snapshot time."""
        self.cursor.execute("""
            SELECT * FROM spot_snapshots
            WHERE address = ? AND snapshot_time = ?
            ORDER BY value DESC
        """, (address, snapshot_time))
        return [dict(row) for row in self.cursor.fetchall()]

    def get_vaults_at_time(self, address: str, snapshot_time: str) -> List[Dict]:
        """Get vault holdings for an address at a specific snapshot time."""
        self.cursor.execute("""
            SELECT * FROM vault_snapshots
            WHERE address = ? AND snapshot_time = ?
            ORDER BY value DESC
        """, (address, snapshot_time))
        return [dict(row) for row in self.cursor.fetchall()]

    def get_latest_snapshot(self, address: str) -> Optional[Dict]:
        """
        Get the most recent snapshot for an address.

        Returns:
            Dict with portfolio data, positions, spot, vaults or None
        """
        self.cursor.execute("""
            SELECT * FROM portfolio_snapshots
            WHERE address = ?
            ORDER BY snapshot_time DESC
            LIMIT 1
        """, (address,))
        row = self.cursor.fetchone()

        if not row:
            return None

        result = dict(row)
        snapshot_time = result['snapshot_time']

        result['positions'] = self.get_positions_at_time(address, snapshot_time)
        result['spot_balances'] = self.get_spot_at_time(address, snapshot_time)
        result['vaults'] = self.get_vaults_at_time(address, snapshot_time)

        return result

    def get_coin_holders_history(
            self,
            coin: str,
            snapshot_time: str = None,
            limit: int = 100
    ) -> List[Dict]:
        """
        Get all holders of a coin at a specific time (or latest).

        Args:
            coin: Coin symbol
            snapshot_time: Optional specific time, defaults to latest
            limit: Max results

        Returns:
            List of position/balance dicts with address
        """
        if not snapshot_time:
            # Get latest snapshot time
            self.cursor.execute("""
                SELECT MAX(snapshot_time) FROM portfolio_snapshots
            """)
            row = self.cursor.fetchone()
            snapshot_time = row[0] if row else None

        if not snapshot_time:
            return []

        # Get perp positions
        self.cursor.execute("""
            SELECT p.*, 'perp' as holding_type
            FROM perp_snapshots p
            WHERE p.coin = ? AND p.snapshot_time = ?
            ORDER BY ABS(p.size) DESC
            LIMIT ?
        """, (coin, snapshot_time, limit))
        perp_results = [dict(row) for row in self.cursor.fetchall()]

        # Get spot balances
        self.cursor.execute("""
            SELECT s.*, 'spot' as holding_type
            FROM spot_snapshots s
            WHERE s.coin = ? AND s.snapshot_time = ?
            ORDER BY s.value DESC
            LIMIT ?
        """, (coin, snapshot_time, limit))
        spot_results = [dict(row) for row in self.cursor.fetchall()]

        return perp_results + spot_results

    def get_snapshot_times(self, limit: int = 100) -> List[str]:
        """Get list of unique snapshot times."""
        self.cursor.execute("""
            SELECT DISTINCT snapshot_time
            FROM portfolio_snapshots
            ORDER BY snapshot_time DESC
            LIMIT ?
        """, (limit,))
        return [row[0] for row in self.cursor.fetchall()]

    # =========================================================================
    # STATS
    # =========================================================================

    def get_stats(self) -> Dict:
        """Get whale storage statistics."""
        stats = {}

        # VIP stats
        stats['vip_count'] = self.get_vip_count()

        # Whale address stats
        self.cursor.execute("SELECT COUNT(*) FROM whale_addresses")
        stats['total_whales'] = self.cursor.fetchone()[0]

        self.cursor.execute("SELECT COUNT(*) FROM whale_addresses WHERE is_active = 1")
        stats['active_whales'] = self.cursor.fetchone()[0]

        # Tier distribution
        stats['tier_stats'] = self.get_tier_stats()

        # Snapshot stats
        self.cursor.execute("SELECT COUNT(*) FROM portfolio_snapshots")
        stats['total_portfolio_snapshots'] = self.cursor.fetchone()[0]

        self.cursor.execute("SELECT COUNT(*) FROM perp_snapshots")
        stats['total_perp_snapshots'] = self.cursor.fetchone()[0]

        self.cursor.execute("SELECT COUNT(*) FROM spot_snapshots")
        stats['total_spot_snapshots'] = self.cursor.fetchone()[0]

        self.cursor.execute("SELECT COUNT(*) FROM vault_snapshots")
        stats['total_vault_snapshots'] = self.cursor.fetchone()[0]

        stats['db_size_mb'] = self.get_db_size_mb()

        return stats