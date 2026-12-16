-- Decks and card reviews (docs/API.md §14). A deck is any record with a live
-- contains edge to a flashcard: no new kind or table for it, only the
-- description below. (A card's props.deck stays: it names the card's Anki
-- deck for the Anki publisher.) A review is a row of its own table, not a node: a
-- review client writes many, none ever changes, and none needs versions,
-- tags or links.

UPDATE edge_type SET description = 'Hierarchy: a session its messages, a note its sections, a deck its cards'
    WHERE name = 'contains';

-- One review of one card, as the review client sent it: the grade (1 to 4
-- for again, hard, good, easy; 0 undoes the card's previous review; -1
-- suspends it, -2 buries it; brain schedules nothing), when the client says
-- it was made, how long it took and in which mode. id is the client's own
-- key, unique among its writer's reviews, so a resend after a lost answer
-- stores nothing new, and no writer learns of another's ids. seq is the
-- order brain received them in and the cursor of GET /v1/reviews: the
-- service writes reviews under the writers' lock (brain_change_lock, held
-- to the commit), so they become visible in seq order and a reader that
-- asks after a cursor skips none.
CREATE TABLE review (
    seq         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id          uuid NOT NULL,
    card_id     uuid NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    grade       smallint NOT NULL CHECK (grade BETWEEN -2 AND 4),
    reviewed_at timestamptz NOT NULL,
    duration_ms integer CHECK (duration_ms >= 0),
    mode        text CHECK (length(mode) BETWEEN 1 AND 64),
    created_by  uuid NOT NULL REFERENCES node(id),
    received_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (created_by, id)
);
CREATE INDEX review_card_idx ON review (card_id, seq);
-- The unique index above, created_by first, serves the foreign key to the
-- writer too.

-- Who wrote it and when it came are the database's, as for every write.
-- Nothing changes a review, and none is deleted but by the purge of its
-- card (docs/schema.md): the foreign key's cascade runs after the card's
-- row is gone, which is how the trigger tells it from a DELETE of reviews.
-- (Row-level security below lets the service delete none; this stops the
-- roles that bypass it.)
CREATE FUNCTION review_write() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'review %: a review never changes; send a new one (grade 0 undoes the last)', OLD.seq;
    END IF;
    IF TG_OP = 'DELETE' THEN
        IF EXISTS (SELECT FROM node WHERE id = OLD.card_id) THEN
            RAISE EXCEPTION 'review %: a review goes only with its card, when the card is purged', OLD.seq;
        END IF;
        RETURN OLD;
    END IF;
    NEW.created_by := brain_actor();
    NEW.received_at := now();
    RETURN NEW;
END $$;

CREATE TRIGGER review_write BEFORE INSERT OR UPDATE OR DELETE ON review
    FOR EACH ROW EXECUTE FUNCTION review_write();

-- A review is seen, and written, by whoever sees its card; no policy lets
-- one change or go.
ALTER TABLE review ENABLE ROW LEVEL SECURITY;
ALTER TABLE review FORCE ROW LEVEL SECURITY;
CREATE POLICY seen ON review FOR SELECT
    USING (EXISTS (SELECT FROM node WHERE id = card_id));
CREATE POLICY written ON review FOR INSERT
    WITH CHECK (EXISTS (SELECT FROM node WHERE id = card_id AND kind = 'flashcard' AND deleted_at IS NULL));
