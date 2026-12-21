ALTER TABLE medicines ADD COLUMN generic_name VARCHAR(150) NULL;
ALTER TABLE medicines ADD COLUMN barcode_sku VARCHAR(100) NULL;
ALTER TABLE medicines ADD COLUMN reorder_level INT NOT NULL DEFAULT 0;
ALTER TABLE medicines ADD UNIQUE INDEX uq_medicine_barcode_sku (barcode_sku);

CREATE TABLE medicine_import_batches (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  created_by INT NOT NULL,
  source_filename VARCHAR(255) NOT NULL,
  status ENUM('preview','imported','cancelled','failed') NOT NULL DEFAULT 'preview',
  total_rows INT UNSIGNED NOT NULL DEFAULT 0,
  valid_rows INT UNSIGNED NOT NULL DEFAULT 0,
  error_rows INT UNSIGNED NOT NULL DEFAULT 0,
  new_medicines INT UNSIGNED NOT NULL DEFAULT 0,
  existing_medicines INT UNSIGNED NOT NULL DEFAULT 0,
  created_count INT UNSIGNED NOT NULL DEFAULT 0,
  updated_count INT UNSIGNED NOT NULL DEFAULT 0,
  skipped_count INT UNSIGNED NOT NULL DEFAULT 0,
  failed_count INT UNSIGNED NOT NULL DEFAULT 0,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  completed_at DATETIME NULL,
  INDEX idx_medicine_import_user_time (created_by, created_at),
  FOREIGN KEY (created_by) REFERENCES users(id)
) ENGINE=InnoDB;

CREATE TABLE medicine_import_rows (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  import_id BIGINT NOT NULL,
  `row_number` INT UNSIGNED NOT NULL,
  status ENUM('ok','warning','error') NOT NULL,
  medicine_action ENUM('create','update') NULL,
  medicine_key VARCHAR(220) NULL,
  medicine_id INT NULL,
  source_data JSON NOT NULL,
  normalized_data JSON NULL,
  messages JSON NOT NULL,
  UNIQUE KEY uq_medicine_import_row (import_id, `row_number`),
  INDEX idx_medicine_import_row_status (import_id, status, `row_number`),
  FOREIGN KEY (import_id) REFERENCES medicine_import_batches(id) ON DELETE CASCADE,
  FOREIGN KEY (medicine_id) REFERENCES medicines(id)
) ENGINE=InnoDB;

ALTER TABLE stock_movements MODIFY COLUMN movement_type
  ENUM('received','sold','dispensed','damaged','expired','adjustment_in',
       'adjustment_out','returned_to_supplier','bulk_import') NOT NULL;
ALTER TABLE stock_movements ADD COLUMN bulk_import_id BIGINT NULL;
ALTER TABLE stock_movements ADD COLUMN bulk_import_row_id BIGINT NULL;
ALTER TABLE stock_movements ADD COLUMN source_filename VARCHAR(255) NULL;
ALTER TABLE stock_movements ADD UNIQUE INDEX uq_stock_movement_import_row (bulk_import_row_id);
ALTER TABLE stock_movements ADD CONSTRAINT fk_stock_bulk_import
  FOREIGN KEY (bulk_import_id) REFERENCES medicine_import_batches(id);
ALTER TABLE stock_movements ADD CONSTRAINT fk_stock_bulk_import_row
  FOREIGN KEY (bulk_import_row_id) REFERENCES medicine_import_rows(id);
