-- Nullable only for pre-v3 records: do not invent historical integrity evidence.
ALTER TABLE checkpoints ADD COLUMN integrity_digest TEXT;
ALTER TABLE checkpoint_writes ADD COLUMN blob_digest TEXT;
