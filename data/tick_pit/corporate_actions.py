"""
Corporate actions handling for PIT correctness.

This implements institutional-grade corporate action management:
- Stock splits
- Dividends
- Mergers
- Spin-offs
- Price adjustments
- Historical tracking
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone, date, timedelta
from enum import Enum
from typing import Dict, List, Optional, Set, Tuple
import hashlib
import math


class ActionType(Enum):
    """Corporate action type enumeration."""
    STOCK_SPLIT = "STOCK_SPLIT"
    REVERSE_SPLIT = "REVERSE_SPLIT"
    CASH_DIVIDEND = "CASH_DIVIDEND"
    STOCK_DIVIDEND = "STOCK_DIVIDEND"
    MERGER = "MERGER"
    SPINOFF = "SPINOFF"
    RIGHTS_OFFERING = "RIGHTS_OFFERING"
    NAME_CHANGE = "NAME_CHANGE"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"


@dataclass(frozen=True, slots=True)
class CorporateAction:
    """
    Corporate action data structure.
    """
    action_id: str
    symbol: str
    action_type: ActionType
    announcement_date: date
    ex_date: date
    record_date: date
    payable_date: Optional[date] = None
    split_ratio: Optional[float] = None  # For splits
    dividend_amount: Optional[float] = None  # For dividends
    new_symbol: Optional[str] = None  # For symbol changes
    description: str = ""
    
    @property
    def action_hash(self) -> str:
        """Compute hash of action for versioning."""
        action_str = "|".join([
            self.action_id,
            self.symbol,
            self.action_type.value,
            self.announcement_date.isoformat(),
            self.ex_date.isoformat(),
            str(self.split_ratio) if self.split_ratio else "",
            str(self.dividend_amount) if self.dividend_amount else "",
            self.new_symbol or ""
        ])
        return hashlib.sha256(action_str.encode()).hexdigest()[:16]
    
    def to_dict(self) -> Dict:
        """Convert to dictionary."""
        return {
            "action_id": self.action_id,
            "symbol": self.symbol,
            "action_type": self.action_type.value,
            "announcement_date": self.announcement_date.isoformat(),
            "ex_date": self.ex_date.isoformat(),
            "record_date": self.record_date.isoformat(),
            "payable_date": self.payable_date.isoformat() if self.payable_date else None,
            "split_ratio": self.split_ratio,
            "dividend_amount": self.dividend_amount,
            "new_symbol": self.new_symbol,
            "description": self.description,
            "action_hash": self.action_hash
        }


class CorporateActionHandler:
    """
    Handles corporate actions for PIT correctness.
    
    Features:
    - Price adjustment for splits
    - Dividend handling
    - Symbol change tracking
    - Historical adjustment tracking
    """
    
    def __init__(self):
        """Initialize corporate action handler."""
        self.actions: Dict[str, CorporateAction] = {}  # action_id -> action
        self.symbol_actions: Dict[str, List[CorporateAction]] = {}  # symbol -> actions
        self.adjustment_history: Dict[str, List[Tuple[datetime, float]]] = {}  # symbol -> [(timestamp, adjustment_factor)]
    
    def add_action(self, action: CorporateAction) -> None:
        """
        Add corporate action.
        
        Args:
            action: Corporate action to add
        """
        if not action.action_id.strip() or not action.symbol.strip():
            raise ValueError("action identity and symbol are required")
        if action.action_type in (ActionType.STOCK_SPLIT, ActionType.REVERSE_SPLIT):
            if action.split_ratio is None or not math.isfinite(action.split_ratio) or action.split_ratio <= 0:
                raise ValueError("split ratio must be finite and positive")
        if action.dividend_amount is not None and (
            not math.isfinite(action.dividend_amount) or action.dividend_amount < 0
        ):
            raise ValueError("dividend amount must be finite and nonnegative")
        previous = self.actions.get(action.action_id)
        if previous is not None:
            if previous != action:
                raise ValueError(f"corporate action identity conflict: {action.action_id}")
            return  # Exact duplicate delivery must not compound adjustments.
        self.actions[action.action_id] = action
        
        if action.symbol not in self.symbol_actions:
            self.symbol_actions[action.symbol] = []
        self.symbol_actions[action.symbol].append(action)
    
    def get_actions_for_symbol(self, 
                             symbol: str,
                             start_date: Optional[date] = None,
                             end_date: Optional[date] = None) -> List[CorporateAction]:
        """
        Get corporate actions for symbol in date range.
        
        Args:
            symbol: Symbol to query
            start_date: Start date (inclusive)
            end_date: End date (inclusive)
            
        Returns:
            List of corporate actions
        """
        if symbol not in self.symbol_actions:
            return []
        
        actions = self.symbol_actions[symbol]
        
        if start_date is None and end_date is None:
            return list(actions)
        
        filtered = []
        for action in actions:
            if start_date and action.ex_date < start_date:
                continue
            if end_date and action.ex_date > end_date:
                continue
            filtered.append(action)
        
        return filtered
    
    def _available_actions(self, symbol: str, as_of: datetime) -> List[CorporateAction]:
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must have an explicit timezone")
        decision = as_of.astimezone(timezone.utc)
        # Date-only publication cannot prove intraday availability. Conservatively
        # expose the event from the following UTC midnight.
        return [
            action for action in self.get_actions_for_symbol(symbol, end_date=decision.date())
            if datetime.combine(action.announcement_date + timedelta(days=1),
                                datetime.min.time(), tzinfo=timezone.utc) <= decision
        ]

    def adjust_price_for_split(self,
                               price: float,
                               symbol: str,
                               as_of: datetime,
                               price_date: Optional[date] = None,
                               *,
                               allow_unbounded: bool = False) -> Tuple[float, Optional[CorporateAction]]:
        """
        Adjust historical price for all cumulative stock splits up to `as_of`.

        D-041: Requires `price_date` (observation date of `price`) unless
        `allow_unbounded=True` is explicitly passed.
        """
        if price_date is None and not allow_unbounded:
            raise ValueError(
                "price_date is required for split adjustment (pass allow_unbounded=True to override)"
            )
        as_of_date = as_of.astimezone(timezone.utc).date()
        if price_date is not None and price_date > as_of_date:
            raise ValueError("price_date cannot be after as_of")

        actions = self._available_actions(symbol, as_of)
        splits = [
            a for a in actions
            if a.action_type in (ActionType.STOCK_SPLIT, ActionType.REVERSE_SPLIT)
            and a.split_ratio is not None
            and (price_date is None or a.ex_date > price_date)
        ]

        if not splits:
            return price, None

        splits.sort(key=lambda a: a.ex_date)
        adjusted_price = price
        for act in splits:
            if act.action_type == ActionType.STOCK_SPLIT:
                adjusted_price = adjusted_price / act.split_ratio
            else:
                adjusted_price = adjusted_price * act.split_ratio

        return adjusted_price, splits[-1]

    def adjust_volume_for_split(self,
                                volume: float,
                                symbol: str,
                                as_of: datetime,
                                price_date: Optional[date] = None,
                                *,
                                allow_unbounded: bool = False) -> Tuple[float, Optional[CorporateAction]]:
        """
        Adjust historical volume for all cumulative stock splits up to `as_of`.
        """
        if price_date is None and not allow_unbounded:
            raise ValueError(
                "price_date is required for split adjustment (pass allow_unbounded=True to override)"
            )
        as_of_date = as_of.astimezone(timezone.utc).date()
        if price_date is not None and price_date > as_of_date:
            raise ValueError("price_date cannot be after as_of")

        actions = self._available_actions(symbol, as_of)
        splits = [
            a for a in actions
            if a.action_type in (ActionType.STOCK_SPLIT, ActionType.REVERSE_SPLIT)
            and a.split_ratio is not None
            and (price_date is None or a.ex_date > price_date)
        ]

        if not splits:
            return volume, None

        splits.sort(key=lambda a: a.ex_date)
        adjusted_volume = volume
        for act in splits:
            if act.action_type == ActionType.STOCK_SPLIT:
                adjusted_volume = adjusted_volume * act.split_ratio
            else:
                adjusted_volume = adjusted_volume / act.split_ratio

        return adjusted_volume, splits[-1]
    
    def get_dividend_adjustment(self,
                               symbol: str,
                               as_of: datetime,
                               price_date: Optional[date] = None) -> float:
        """
        Get dividend adjustment for symbol.
        
        Args:
            symbol: Symbol
            as_of: As-of timestamp
            
        Returns:
            Total dividend amount
        """
        as_of_date = as_of.astimezone(timezone.utc).date()
        
        # Get relevant dividends
        actions = self._available_actions(symbol, as_of)
        dividends = [a for a in actions if a.action_type == ActionType.CASH_DIVIDEND
                     and (price_date is None or a.ex_date > price_date)]
        
        total_dividend = sum(d.dividend_amount or 0 for d in dividends)
        
        return total_dividend
    
    def resolve_symbol(self,
                      symbol: str,
                      as_of: datetime) -> str:
        """
        Resolve symbol considering symbol changes.
        
        Args:
            symbol: Symbol to resolve
            as_of: As-of timestamp
            
        Returns:
            Correct symbol for as-of date
        """
        as_of_date = as_of.astimezone(timezone.utc).date()
        
        # Get relevant symbol changes
        actions = self._available_actions(symbol, as_of)
        symbol_changes = [a for a in actions if a.action_type == ActionType.SYMBOL_CHANGE]
        
        if not symbol_changes:
            return symbol
        
        # Apply most recent symbol change
        most_recent = max(symbol_changes, key=lambda a: a.ex_date)
        
        return most_recent.new_symbol or symbol
    
    def get_adjustment_history(self, symbol: str) -> List[Tuple[datetime, float]]:
        """
        Get adjustment history for symbol.
        
        Args:
            symbol: Symbol to query
            
        Returns:
            List of (timestamp, adjustment_factor) tuples
        """
        return self.adjustment_history.get(symbol, [])
    
    def track_adjustment(self,
                        symbol: str,
                        timestamp: datetime,
                        adjustment_factor: float) -> None:
        """
        Track price adjustment for symbol.
        
        Args:
            symbol: Symbol
            timestamp: Adjustment timestamp
            adjustment_factor: Adjustment factor (e.g., 0.5 for 2-for-1 split)
        """
        if symbol not in self.adjustment_history:
            self.adjustment_history[symbol] = []
        
        self.adjustment_history[symbol].append((timestamp, adjustment_factor))
    
    def create_pit_adjusted_price(self,
                                   original_price: float,
                                   symbol: str,
                                   as_of: datetime,
                                   price_date: Optional[date] = None,
                                   *,
                                   allow_unbounded: bool = False) -> Dict:
        """
        Create PIT-adjusted price with full adjustment tracking.
        """
        # Adjust for splits (D-051: never silently bypass price_date requirement)
        adjusted_price, split_action = self.adjust_price_for_split(
            original_price, symbol, as_of, price_date=price_date,
            allow_unbounded=allow_unbounded,
        )
        
        # Get dividend adjustment
        dividend = self.get_dividend_adjustment(symbol, as_of, price_date=price_date)
        
        # Resolve symbol
        resolved_symbol = self.resolve_symbol(symbol, as_of)
        
        return {
            "original_price": original_price,
            "adjusted_price": adjusted_price,
            "symbol": symbol,
            "resolved_symbol": resolved_symbol,
            "split_action": split_action.to_dict() if split_action else None,
            "dividend_adjustment": dividend,
            "as_of": as_of.isoformat(),
            "adjustment_factor": adjusted_price / original_price if original_price > 0 else 1.0
        }


__all__ = [
    "ActionType",
    "CorporateAction",
    "CorporateActionHandler"
]