"""Betting management and tracking."""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from generic_poker.config.loader import BettingStructure
from generic_poker.game.pot import Pot
from generic_poker.game.table import Player, Table

logger = logging.getLogger(__name__)


class BetType(Enum):
    """Types of bets in a round."""

    ANTE = "ante"
    BLIND = "blind"
    BRING_IN = "bring_in"
    SMALL = "small"
    BIG = "big"


@dataclass
class BetConfig:
    """Configuration for a betting round."""

    min_bet: int
    max_bet: int | None = None  # None for no-limit
    min_raise: int | None = None  # For no-limit/pot-limit games


@dataclass
class PlayerBet:
    """Tracks a player's betting in the current round."""

    amount: int = 0
    has_acted: bool = False  # True if player has taken an action this round
    posted_blind: bool = False  # True if this bet was a blind
    is_all_in: bool = False


class BettingManager(ABC):
    """
    Abstract base class for betting managers.

    Different implementations handle different betting structures
    (limit, no-limit, pot-limit).
    """

    def __init__(self, table: "Table"):
        """Initialize betting manager."""
        self.table = table  # Reference to Table for active players
        self.pot = Pot()
        self.current_bets: dict[str, PlayerBet] = {}  # player_id -> bet info
        self.current_bet: int = 0  # Highest bet in current round
        self.betting_round: int = 0  # Track which betting round we're in
        self.last_raise_size = 0  # Track minimum raise rules (still needed?)
        self.small_bet: int = 0
        self.bring_in_posted = False  # Track if bring-in has been posted
        self.last_actor_id: str | None = None  # Track last player to act
        # Limit raise cap (Robert's Rules, Betting & Raising rule 4): a bet and
        # max_raises raises when 3+ live players; unlimited heads-up. Set by Game.
        self.raise_count: int = 0
        self.cap_reached: bool = False
        self.max_raises: int = 3
        self.raise_cap_enabled: bool = True  # False = unlimited raises (table override)
        # Per-hand money cap (BACKLOG 6.2.13 "cap game"): max total chips a player
        # may contribute across a whole hand. 0 = no cap. Set by Game.
        self.hand_cap: int = 0
        self.hand_contributed: dict[str, int] = {}  # player_id -> chips put in this hand
        # Stud 4th-street open-pair double bet (Robert's Rules 8.7). Set by Game.
        self.open_pair_double_rule: bool = False
        self.big_increment_engaged: bool = False  # a big-size raise was made on 4th street

    def can_act(self, player) -> bool:
        """Active player who can still wager — has effective (cap-aware) chips.

        A player capped out by the per-hand money cap has chips left but no
        spendable chips this hand, so they're treated as all-in like a stack-0
        player.
        """
        return player.is_active and self.effective_stack(player.id, player.stack) > 0

    def _live_player_count(self) -> int:
        """Active players who can still act (not all-in, not capped out)."""
        return sum(1 for p in self.table.players.values() if self.can_act(p))

    def _counts_as_completion(self, amount: int) -> bool:
        """True if this wager merely completes a bring-in to a full bet (not a raise)."""
        return False

    def is_raise_capped(self) -> bool:
        """Whether further raises are barred by the limit raise cap.

        Robert's Rules B&R 4-5: with 3+ live players, a bet and max_raises
        raises; heads-up raising is unlimited, but a cap already reached is
        not lifted by a fold that leaves two players.
        """
        if not self.raise_cap_enabled:
            return False
        if self.raise_count < self.max_raises:
            return False
        return self.cap_reached or self._live_player_count() >= 3

    def effective_stack(self, player_id: str, real_stack: int) -> int:
        """A player's spendable stack this hand, clamped by the per-hand money cap.

        Returns ``real_stack`` when no cap is set. With a cap, returns
        ``min(real_stack, cap - already_contributed_this_hand)`` — when this hits
        0 the player is "capped out" and treated as all-in for the rest of the
        hand (BACKLOG 6.2.13). Forced bets (blinds/antes) count toward the cap.
        """
        if self.hand_cap <= 0:
            return real_stack
        remaining = self.hand_cap - self.hand_contributed.get(player_id, 0)
        return max(0, min(real_stack, remaining))

    def get_main_pot_amount(self) -> int:
        """Get the amount in the current round's main pot."""
        return self.pot.round_pots[-1].main_pot.amount

    def get_side_pot_count(self) -> int:
        """Get the number of side pots in the current round."""
        return len(self.pot.round_pots[-1].side_pots)

    def get_side_pot_amount(self, index: int) -> int:
        """Get the amount in the specified side pot for the current round."""
        return self.pot.round_pots[-1].side_pots[index].amount

    def get_total_pot(self) -> int:
        """Get the total pot amount across all pots in the current round."""
        return self.pot.total

    def get_ante_total(self) -> int:
        """Get the total pot amount across all pots in the current round."""
        return self.pot.ante_total

    def settle_pots(self) -> None:
        """Finalise the pot structure before awarding (see Pot.settle)."""
        self.pot.settle({p.id for p in self.table.players.values() if p.is_active})

    def award_pots(
        self, winners: list[Player], side_pot_index: int | None = None, award_amount: int | None = None
    ) -> None:
        """
        Award main or specified side pot to winners, updating stacks.

        Args:
            winners: List of players who won
            side_pot_index: Index of side pot to award (None for main pot)
            award_amount: Specific amount to award (if None, awards full pot)
        """
        if not winners:
            logger.error("No winners to award pots")
            return

        pot = (
            self.pot.round_pots[-1].side_pots[side_pot_index]
            if side_pot_index is not None
            else self.pot.round_pots[-1].main_pot
        )

        total_pot_amount = pot.amount

        # Determine how much to award
        if award_amount is None:
            # Award the full pot
            amount_to_award = total_pot_amount
            is_full_pot = True
        else:
            # Award the specified amount
            amount_to_award = min(award_amount, total_pot_amount)  # Don't award more than available
            is_full_pot = amount_to_award >= total_pot_amount

        # Don't award anything if the amount is zero
        if amount_to_award <= 0:
            logger.debug(f"No pot to award (amount: ${amount_to_award})")
            return

        if len(winners) == 1:
            winners[0].stack += amount_to_award
            logger.info(f"Awarded pot of ${amount_to_award} to {winners[0].name}")
        else:
            amount_per_player = amount_to_award // len(winners)
            remainder = amount_to_award % len(winners)
            for i, winner in enumerate(winners):
                player_award = amount_per_player + (1 if i < remainder else 0)
                winner.stack += player_award
                logger.info(f"Awarded ${player_award} to {winner.name} from split pot")

        # Only clear the pot if we're awarding the full amount
        if is_full_pot:
            self.pot.award_to_winners(winners, side_pot_index)  # Clears pot
        else:
            # For partial awards, we reduce the pot by the awarded amount
            self.pot.award_partial_to_winners(winners, side_pot_index, amount_to_award)

    def get_side_pot_eligible_players(self, index: int) -> set[str]:
        """Get eligible players for a side pot."""
        return self.pot.round_pots[-1].side_pots[index].eligible_players

    def get_additional_required(self, player_id: str) -> int:
        """
        Get additional chips required for player to meet the current bet.

        This returns the number of chips that will be deducted from the player's stack
        if they call the current bet.

        Args:
            player_id: ID of player to check

        Returns:
            Additional chips required to call
        """
        # Use get_required_bet which properly handles antes
        return self.get_required_bet(player_id)

    @abstractmethod
    def get_min_bet(self, player_id: str, bet_type: BetType) -> int:
        """
        Get minimum total bet amount required for a valid action.

        This represents the total amount a player must have bet after the action,
        not just the additional chips needed. The returned value can be directly
        used as the 'amount' parameter in place_bet().

        For a call, this returns the current bet amount.
        For an initial bet (when no one has bet), this returns the minimum opening bet.

        Args:
            player_id: ID of player to check
            bet_type: Type of bet being made

        Returns:
            Total minimum bet amount in chips
        """
        pass

    @abstractmethod
    def get_min_raise(self, player_id: str) -> int:
        """
        Get minimum total bet amount for a valid raise.

        This represents the total amount a player must have bet to make a valid raise,
        not just the additional chips needed. The returned value can be directly
        used as the 'amount' parameter in place_bet().

        Args:
            player_id: ID of player to check

        Returns:
            Total minimum raise amount in chips
        """
        pass

    @abstractmethod
    def get_max_bet(self, player_id: str, bet_type: BetType, player_stack: int) -> int:
        """
        Get maximum total bet amount allowed.

        This represents the total amount a player can bet after the action,
        not just the additional chips needed. The returned value can be directly
        used as the 'amount' parameter in place_bet().

        Args:
            player_id: ID of player to check
            bet_type: Type of bet being made
            player_stack: Player's available stack size

        Returns:
            Total maximum bet amount in chips
        """
        pass

    @abstractmethod
    def validate_bet(self, player_id: str, amount: int, player_stack: int, bet_type: BetType = BetType.BIG) -> bool:
        """
        Validate if a bet is legal.

        Args:
            player_id: ID of betting player
            amount: Total amount player will have bet
            player_stack: Player's current stack

        Returns:
            True if bet is valid, False otherwise
        """
        pass

    def place_bet(
        self,
        player_id: str,
        amount: int,
        stack: int,
        is_forced: bool = False,
        bet_type: BetType = BetType.BIG,
        is_ante: bool = False,
        dead_ante: bool = False,
    ) -> None:
        """
        Place a bet for a player.

        Args:
            player_id: ID of betting player
            amount: Total amount player will have bet in this round after this action.
                    This is the total for the current round only, not across all rounds.
                    Use get_amount_to_add() to compute the incremental chips needed.
            stack: Player's chip stack before this bet
            is_forced: Whether this is a forced bet (blind/ante)
            bet_type: Type of bet being placed
            is_ante: Whether this is specifically an ante
            dead_ante: With is_ante, the ante is posted by this one player for
                the whole table (big-blind ante) and is dead money in the pot

        Examples:
            # Round 1: P1 opens for 100
            betting.place_bet("P1", 100, 1000)  # Adds 100, stack becomes 900

            # Round 1: P2 raises to 300
            betting.place_bet("P2", 300, 1000)  # Adds 300, stack becomes 700

            # Round 2: P1 bets 200 anew
            betting.place_bet("P1", 200, 900)  # Adds 200, stack becomes 700
        """
        if is_ante:
            # For antes, amount_to_add is simply the ante amount
            amount_to_add = amount

            # Skip validation for forced bets
            if not is_forced and not self.validate_bet(player_id, amount, stack, bet_type):
                raise ValueError(f"Invalid bet: {amount}")

            # A per-hand money cap makes the player all-in once their cap is reached.
            is_all_in = amount_to_add >= self.effective_stack(player_id, stack)

            # For antes, don't update current_bets (betting amount) - keep existing betting amount
            # Antes are tracked separately in the pot
            existing_bet = self.current_bets.get(player_id, PlayerBet())

            # Track the last actor (only for non-forced bets)
            if not is_forced:
                self.last_actor_id = player_id

            # Update pot with the ante amount
            if dead_ante:
                self.pot.add_dead_ante(player_id, amount_to_add, is_all_in)
            else:
                self.pot.add_bet(player_id, amount, is_all_in, stack, is_ante=True)
            self.hand_contributed[player_id] = self.hand_contributed.get(player_id, 0) + amount_to_add

        else:
            # Regular betting logic
            current_bet = self.current_bets.get(player_id, PlayerBet()).amount
            amount_to_add = amount - current_bet

            # Skip validation for forced bets
            if not is_forced and not self.validate_bet(player_id, amount, stack, bet_type):
                raise ValueError(f"Invalid bet: {amount}")

            # A per-hand money cap makes the player all-in once their cap is reached.
            is_all_in = amount_to_add >= self.effective_stack(player_id, stack)

            # Track raise size if this bet is raising
            if amount > self.current_bet:
                raise_size = amount - self.current_bet
                self.last_raise_size = max(self.last_raise_size, raise_size)
                if not is_forced and self.current_bet > 0 and not self._counts_as_completion(amount):
                    # A voluntary increase over an existing wager is a raise
                    self.raise_count += 1
                    if self.raise_count >= self.max_raises and self._live_player_count() >= 3:
                        # Cap locks in with 3+ players and survives later folds
                        self.cap_reached = True
                if not is_forced and getattr(self, "big_bet", 0) and raise_size >= self.big_bet:
                    self.big_increment_engaged = True

            # Update player bet tracking
            existing_bet = self.current_bets.get(player_id, PlayerBet())
            new_bet = PlayerBet()
            new_bet.amount = current_bet + amount_to_add
            new_bet.has_acted = not is_forced
            new_bet.posted_blind = (is_forced and not is_ante) or existing_bet.posted_blind  # Preserve blind flag
            new_bet.is_all_in = is_all_in

            self.current_bets[player_id] = new_bet

            # Track the last actor (only for non-forced bets)
            if not is_forced:
                self.last_actor_id = player_id

            # Update pot with the additional amount
            if amount_to_add > 0:
                self.pot.add_bet(player_id, amount, is_all_in, stack, is_ante=False)
                self.hand_contributed[player_id] = self.hand_contributed.get(player_id, 0) + amount_to_add

            # Update current bet if this is highest
            self.current_bet = max(self.current_bet, amount)

            if bet_type == BetType.BRING_IN:
                self.bring_in_posted = True

    def get_amount_to_add(self, player_id: str, proposed_total: int) -> int:
        """
        Calculate how much more a player needs to add to reach a proposed total bet.

        Args:
            player_id: ID of player
            proposed_total: Total amount player wants to bet

        Returns:
            Amount player needs to add to reach proposed total

        Example:
            # P1 has bet 100, wants to know how much to add to bet 300 total
            amount_to_add = betting.get_amount_to_add("P1", 300)  # Returns 200
        """
        current_bet = self.current_bets.get(player_id, PlayerBet()).amount
        return proposed_total - current_bet

    def get_stack_impact(self, player_id: str, proposed_total: int) -> tuple[int, int]:
        """
        Calculate impact on player's stack for a proposed bet.

        Args:
            player_id: ID of player
            proposed_total: Total amount player wants to bet

        Returns:
            Tuple of (amount_to_add, new_stack)
            where amount_to_add is how much more needs to be bet
            and new_stack is what their stack will be after the bet

        Example:
            # P1 has stack of 1000, has bet 100, wants to bet 300 total
            amount_to_add, new_stack = betting.get_stack_impact("P1", 300)
            # Returns (200, 800)
        """
        amount_to_add = self.get_amount_to_add(player_id, proposed_total)
        current_stack = self.table.get_player_stack(player_id)  # Need to add this method
        return amount_to_add, current_stack - amount_to_add

    def get_required_bet(self, player_id: str) -> int:
        """Get amount player needs to bet to call."""
        player_bet_info = self.current_bets.get(player_id, PlayerBet())
        current_bet = player_bet_info.amount

        # Amount needed to call is simply the difference between table current bet and player's current bet
        # Antes are tracked separately and don't affect betting requirements
        required = self.current_bet - current_bet

        return max(0, required)

    def round_complete(self) -> bool:
        """
        Check if betting round is complete.

        Round is complete when:
        1. All active players have acted
        2. All active players have matched the current bet or are all-in
        """
        # Players who are all-in (stack 0) cannot act and must not hold up the round —
        # e.g. a player all-in on an earlier street has no bet entry in this round.
        active_players = [p.id for p in self.table.players.values() if self.can_act(p)]

        # Check that every active player has a bet entry and has acted
        for player_id in active_players:
            if player_id not in self.current_bets:
                return False
            if not self.current_bets[player_id].has_acted:
                return False

        # Check that all active players have matched the current bet (or are all-in).
        # Comparing against current_bet (not just against each other) matters when the
        # highest bet came from an all-in player: the remaining players still owe a response.
        for player_id in active_players:
            bet = self.current_bets[player_id]
            if not bet.is_all_in and bet.amount < self.current_bet:
                return False

        return True

    def new_round(self, preserve_current_bet: bool = False) -> None:
        """
        Start a new betting round or continue within the current round after blinds.

        Args:
            preserve_current_bet: If True, continue current round (e.g., blinds to betting),
                                preserving bet amount and blind bets; if False, start a new round.
        """
        if preserve_current_bet:
            # Continue same round, preserve current bet but reset 'has_acted' flags
            current = self.current_bet
        else:
            # True new round (e.g., after dealing)
            self.current_bets.clear()
            current = 0
            self.betting_round += 1
            self.pot.end_betting_round()  # Start new Pot round
            self.bring_in_posted = False  # Reset at the start of each betting round
            self.raise_count = 0
            self.cap_reached = False
            self.big_increment_engaged = False
        self.current_bet = current

    def new_hand(self) -> None:
        """Start a new hand."""
        self.current_bets.clear()
        self.current_bet = 0
        self.betting_round = 0
        self.bring_in_posted = False
        self.last_raise_size = 0  # Reset last raise size for new hand
        self.raise_count = 0
        self.cap_reached = False
        self.big_increment_engaged = False
        self.hand_contributed.clear()  # Reset per-hand money-cap tracking
        self.pot.new_hand()  # Reset pot for new hand


class LimitBettingManager(BettingManager):
    """Betting manager for limit games."""

    def __init__(self, table: "Table", small_bet: int, big_bet: int):
        """
        Initialize limit betting manager.

        Args:
            small_bet: Size of small bets
            big_bet: Size of big bets
        """
        assert small_bet is not None and small_bet > 0, "small_bet must be set"
        super().__init__(table)
        self.small_bet = small_bet
        self.big_bet = big_bet

    def get_min_bet(self, player_id: str, bet_type: BetType) -> int:
        """
        Get minimum bet size.

        Returns the total amount the player must have bet to make a valid bet.
        In limit games with blinds, this is the current bet amount.
        """
        if bet_type == BetType.BRING_IN:
            return self.bring_in  # Assuming bring_in is passed to BettingManager somehow
        return self.current_bet  # Antes don’t affect this

    def _counts_as_completion(self, amount: int) -> bool:
        """Completing an uncompleted bring-in to the full small bet is not a raise
        (Robert's Rules 8.6)."""
        return self.bring_in_posted and self.current_bet < self.small_bet and amount <= self.small_bet

    def open_pair_double_now(self) -> bool:
        """True when the stud 4th-street open-pair double-bet option applies
        (Robert's Rules 8.7): rule enabled, on the second betting round, and an
        active player shows a pair among their upcards."""
        if not self.open_pair_double_rule or self.betting_round != 1:
            return False
        from generic_poker.core.card import Visibility

        for player in self.table.players.values():
            if not player.is_active:
                continue
            up_ranks = [c.rank for c in player.hand.get_cards() if c.visibility == Visibility.FACE_UP]
            if len(up_ranks) != len(set(up_ranks)):
                return True
        return False

    def get_min_raise(self, player_id: str) -> int:
        """
        Get minimum amount for a raise.

        In limit games:
        - Minimum raise is fixed at current bet + one bet unit (small or big depending on round)
        - This is also the maximum raise (only one bet size allowed in limit)
        """
        if self.current_bet == 0:
            # Opening bet - use the appropriate bet size for the round
            bet_size = self.small_bet if self.betting_round < 2 else self.big_bet
            return bet_size

        # Raise amount is fixed in limit games
        bet_size = self.small_bet if self.betting_round < 2 else self.big_bet
        if self.betting_round == 1 and self.big_increment_engaged:
            # Open-pair double bet engaged: all further raises use the big bet
            bet_size = self.big_bet
        return self.current_bet + bet_size

    def get_max_bet(self, player_id: str, bet_type: BetType, stack: int) -> int:
        """
        Get maximum bet size.

        Returns the total amount the player can bet.
        In limit games, this is the current bet plus one bet unit (small or big depending on round).
        """
        stack = self.effective_stack(player_id, stack)  # honor the per-hand money cap
        current_bet = self.current_bets.get(player_id, PlayerBet()).amount
        bet_size = self.small_bet if self.betting_round < 2 else self.big_bet

        # If there's already a bet, the max is current bet + one bet unit
        if self.current_bet > 0:
            max_bet = self.current_bet + bet_size
        else:
            # Otherwise just the bet unit itself
            max_bet = bet_size

        # Can't bet more than stack
        return min(max_bet, current_bet + stack)

    def validate_bet(self, player_id: str, amount: int, player_stack: int, bet_type: BetType = BetType.BIG) -> bool:
        """
        Validate bet is correct size for limit game.

        Args:
            player_id: ID of betting player
            amount: Total amount player will have bet
            player_stack: Player's current stack
            bet_type: Whether this betting round is a small or big bet

        Returns:
            True if bet is valid, False otherwise
        """
        player_stack = self.effective_stack(player_id, player_stack)  # honor the per-hand money cap
        current_bet = self.current_bets.get(player_id, PlayerBet()).amount
        to_call = self.current_bet - current_bet
        bet_size = self.small_bet if bet_type == BetType.SMALL else self.big_bet

        if amount == 0:  # Check/fold always valid
            return True

        # All-in for less than call amount is valid
        if amount < self.current_bet and amount == current_bet + player_stack:
            return True

        if amount == self.current_bet:  # Calling exact amount is valid
            return to_call <= player_stack

        # Stud post-bring-in completion
        if bet_type == BetType.SMALL and amount == self.small_bet and self.betting_round <= 2:
            # Only the chips still to be added must fit the stack: the bring-in
            # player completing has part of the small bet in already.
            return amount - current_bet <= player_stack

        # Stud 4th-street open pair: the big bet is also a legal size
        if self.open_pair_double_now() and amount in (self.big_bet, self.current_bet + self.big_bet):
            return amount - current_bet <= player_stack

        # Once a big bet has gone in on 4th street, raises stay at the big bet
        # even if the player showing the pair has since folded (get_min_raise
        # already quotes that size).
        if self.betting_round == 1 and self.big_increment_engaged and amount == self.current_bet + self.big_bet:
            return amount - current_bet <= player_stack

        # Standard limit betting
        if all(bet.posted_blind for bet in self.current_bets.values()):
            # First bet in the round should be exactly the bet unit
            if amount == bet_size:
                return amount <= player_stack

        # For raises, must be exactly current bet + one bet unit
        if amount == self.current_bet + bet_size:
            return amount - current_bet <= player_stack

        # Allow all-in raises for less than the full raise amount
        return amount > self.current_bet and amount == current_bet + player_stack


class NoLimitBettingManager(BettingManager):
    """Betting manager for no-limit games."""

    def __init__(self, table: "Table", small_bet: int):
        """
        Initialize no-limit betting manager.

        Args:
            small_bet: Minimum bet size (usually equal to big blind)
        """
        assert small_bet > 0, "small_bet must be set"
        super().__init__(table)
        self.small_bet = small_bet
        self.last_raise_size = small_bet  # Initialize to small bet

    def get_min_bet(self, player_id: str, bet_type: BetType) -> int:
        """
        Get minimum bet allowed.

        Returns the total amount the player must have bet to make a valid bet.
        In no-limit, this is either the current bet (for calls) or the small bet (for opening bets).
        """
        if self.current_bet == 0:
            return self.small_bet  # Minimum opening bet
        return self.current_bet  # Minimum to call is the current bet

    def get_min_raise(self, player_id: str) -> int:
        """
        Get minimum amount for a raise (not just a call).

        In no-limit:
        - Minimum raise is current bet + max(BB, previous raise size)
        """
        if self.current_bet == 0:
            return self.small_bet

        # For raising, minimum is current bet plus at least
        # the size of the previous raise (or BB if larger)
        min_raise_increment = max(self.small_bet, self.last_raise_size)
        return self.current_bet + min_raise_increment

    def get_max_bet(self, player_id: str, bet_type: BetType, player_stack: int) -> int:
        """
        Get maximum bet size.

        Returns the total amount the player can bet.
        In No Limit, this is their current bet plus their entire stack.
        """
        player_stack = self.effective_stack(player_id, player_stack)  # honor the per-hand money cap
        current_bet = self.current_bets.get(player_id, PlayerBet()).amount
        return current_bet + player_stack  # Total bet including what's already in

    def validate_bet(self, player_id: str, amount: int, player_stack: int, bet_type: BetType = BetType.BIG) -> bool:
        """
        Validate bet in no-limit game.

        Args:
            player_id: ID of betting player
            amount: Total amount player will have bet
            player_stack: Player's current stack

        Returns:
            True if bet is valid, False otherwise
        """
        if amount == 0:  # Check/fold always valid
            return True

        player_stack = self.effective_stack(player_id, player_stack)  # honor the per-hand money cap
        current_bet = self.current_bets.get(player_id, PlayerBet()).amount
        to_call = self.current_bet - current_bet

        # Allow all-in bets (calls or raises) for the player's full stack
        if amount == current_bet + player_stack or amount == player_stack:
            return True

        if amount == self.current_bet:  # Calling exact amount is valid
            return to_call <= player_stack

        # For raises:
        min_raise = self.get_min_raise(player_id)
        # Can't raise more than stack
        self.get_max_bet(player_id, BetType.BIG, player_stack)

        # Must be at least minimum raise unless all-in
        if amount < min_raise:
            return False

        # Can't bet more than stack
        additional_needed = amount - current_bet
        return not additional_needed > player_stack


class PotLimitBettingManager(BettingManager):
    """Betting manager for pot-limit games."""

    def __init__(self, table: "Table", small_bet: int):
        """
        Initialize pot-limit betting manager.

        Args:
            small_bet: Minimum bet size
        """
        assert small_bet > 0, "small_bet must be set"
        super().__init__(table)
        self.small_bet = small_bet
        self.last_raise_size = 0

    def get_min_bet(self, player_id: str, bet_type: BetType) -> int:
        """
        Get minimum bet allowed.

        Returns the total amount the player must have bet to make a valid bet.
        In pot-limit, this is either the current bet (for calls) or the small bet (for opening bets).
        """
        if self.current_bet == 0:
            return self.small_bet  # Minimum opening bet
        return self.current_bet  # Minimum to call is the current bet

    def get_min_raise(self, player_id: str) -> int:
        """
        Get minimum amount for a raise (not just a call).

        In pot-limit:
        - Minimum raise is current bet + max(BB, previous raise size)
        """
        if self.current_bet == 0:
            return self.small_bet

        # For raising, minimum is current bet plus at least
        # the size of the previous raise (or BB if larger)
        min_raise_increment = max(self.small_bet, self.last_raise_size)

        return self.current_bet + min_raise_increment

    def get_max_bet(self, player_id: str, bet_type: BetType, player_stack: int) -> int:
        """
        Get maximum bet size.

        Returns the total amount the player can bet.
        In Pot Limit: max bet = current bet + pot after call
        """
        player_stack = self.effective_stack(player_id, player_stack)  # honor the per-hand money cap
        current_bet = self.current_bets.get(player_id, PlayerBet()).amount
        call_amount = self.current_bet - current_bet

        # Calculate pot size after call
        # Antes are not included in the pot for betting purposes in the first round

        # pot_after_call = self.pot.total(exclude_antes=(self.betting_round == 0)) + call_amount
        pot_after_call = self.get_total_pot() - self.get_ante_total() + call_amount

        max_bet = self.current_bet + pot_after_call

        # Can't bet more than stack
        max_player_bet = current_bet + player_stack
        return min(max_bet, max_player_bet)

    def validate_bet(self, player_id: str, amount: int, player_stack: int, bet_type: BetType = BetType.BIG) -> bool:
        """
        Validate bet in pot-limit game.

        Args:
            player_id: ID of betting player
            amount: Total amount player will have bet
            player_stack: Player's current stack

        Returns:
            True if bet is valid, False otherwise
        """
        if amount == 0:  # Check/fold always valid
            return True

        player_stack = self.effective_stack(player_id, player_stack)  # honor the per-hand money cap
        current_bet = self.current_bets.get(player_id, PlayerBet()).amount
        to_call = self.current_bet - current_bet

        # An all-in is valid even when it's short of the minimum raise (or below
        # the call amount), as long as it doesn't exceed the pot-limit maximum.
        # get_valid_actions offers exactly this bet to a short-stacked player.
        if amount == current_bet + player_stack:
            return amount <= self.get_max_bet(player_id, bet_type, player_stack)

        if amount == self.current_bet:  # Calling exact amount is valid
            return to_call <= player_stack

        # For raises:
        min_raise = self.get_min_raise(player_id)
        max_raise = self.get_max_bet(player_id, BetType.BIG, player_stack)

        # Must be between min raise and max pot limit
        if amount < min_raise:
            return False

        if amount > max_raise:
            return False

        # Can't bet more than stack
        additional_needed = amount - current_bet
        return not additional_needed > player_stack


def create_betting_manager(
    structure: BettingStructure, small_bet: int, big_bet: int | None = None, table: Optional["Table"] = None
) -> BettingManager:
    """
    Factory function to create appropriate betting manager.

    Args:
        structure: Type of betting structure
        small_bet: Small bet/min bet size
        big_bet: Big bet size (for limit games)
        table: Table object for player access

    Returns:
        Configured betting manager
    """
    assert small_bet is not None and small_bet > 0, "small_bet must be set"

    if structure == BettingStructure.LIMIT:
        if big_bet is None:
            raise ValueError("Big bet size required for limit games")
        return LimitBettingManager(table, small_bet, big_bet)

    if structure == BettingStructure.NO_LIMIT:
        return NoLimitBettingManager(table, small_bet)

    if structure == BettingStructure.POT_LIMIT:
        return PotLimitBettingManager(table, small_bet)

    raise ValueError(f"Unknown betting structure: {structure}")
