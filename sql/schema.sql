CREATE TABLE Customers (
    customerId NVARCHAR(64) COLLATE Latin1_General_100_BIN2 NOT NULL PRIMARY KEY,
    name NVARCHAR(200) NOT NULL,
    eligibilityStatus NVARCHAR(20) NOT NULL CHECK (eligibilityStatus IN ('ELIGIBLE', 'BLOCKED'))
);

CREATE TABLE Products (
    productId NVARCHAR(64) COLLATE Latin1_General_100_BIN2 NOT NULL PRIMARY KEY,
    name NVARCHAR(200) NOT NULL,
    unitPrice DECIMAL(18,2) NOT NULL CHECK (unitPrice >= 0),
    availableQuantity INT NOT NULL CHECK (availableQuantity >= 0),
    reservedQuantity INT NOT NULL CHECK (reservedQuantity >= 0)
);

CREATE TABLE Orders (
    orderId NVARCHAR(120) COLLATE Latin1_General_100_BIN2 NOT NULL PRIMARY KEY,
    customerId NVARCHAR(64) COLLATE Latin1_General_100_BIN2 NULL,
    status NVARCHAR(20) NOT NULL CHECK (status IN ('PROCESSING', 'CONFIRMED', 'REJECTED', 'FAILED')),
    reason NVARCHAR(40) NULL,
    reasonDetail NVARCHAR(500) NULL,
    subtotal DECIMAL(18,2) NULL,
    discount DECIMAL(18,2) NULL,
    deliveryCharge DECIMAL(18,2) NULL,
    totalAmount DECIMAL(18,2) NULL,
    paymentMethod NVARCHAR(20) NULL,
    deliveryType NVARCHAR(20) NULL,
    receivedAt DATETIME2(0) NULL,
    processedAt DATETIME2(0) NULL,
    inventoryStatus NVARCHAR(20) NOT NULL CHECK (inventoryStatus IN ('NONE', 'RESERVED', 'CONSUMED', 'RELEASED')),
    notificationStatus NVARCHAR(20) NULL CHECK (notificationStatus IN ('SENT', 'FAILED')),
    executionName NVARCHAR(100) COLLATE Latin1_General_100_BIN2 NOT NULL,
    submittedOrderId NVARCHAR(64) COLLATE Latin1_General_100_BIN2 NULL
);

CREATE TABLE OrderItems (
    orderId NVARCHAR(120) COLLATE Latin1_General_100_BIN2 NOT NULL REFERENCES Orders (orderId),
    productId NVARCHAR(64) COLLATE Latin1_General_100_BIN2 NOT NULL REFERENCES Products (productId),
    quantity INT NOT NULL CHECK (quantity > 0),
    unitPrice DECIMAL(18,2) NOT NULL,
    lineTotal DECIMAL(18,2) NOT NULL,
    PRIMARY KEY (orderId, productId)
);

CREATE TABLE Payments (
    orderId NVARCHAR(120) COLLATE Latin1_General_100_BIN2 NOT NULL PRIMARY KEY REFERENCES Orders (orderId),
    status NVARCHAR(20) NOT NULL CHECK (status IN ('SUCCEEDED', 'REFUNDED')),
    amount DECIMAL(18,2) NOT NULL,
    paymentMethod NVARCHAR(20) NOT NULL,
    transactionId NVARCHAR(64) NOT NULL,
    createdAt DATETIME2(0) NOT NULL,
    refundedAt DATETIME2(0) NULL
);

CREATE INDEX IX_Orders_processedAt ON Orders (processedAt) INCLUDE (status, totalAmount);
