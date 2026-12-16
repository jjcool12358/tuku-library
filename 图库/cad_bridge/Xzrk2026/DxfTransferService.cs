using System;
using System.IO;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;

namespace MyToolBox
{
    public static class DxfTransferService
    {
        public static string ReserveOutputPath(string outDir, string baseName)
        {
            string outPath = Path.Combine(outDir, baseName + ".dxf");
            int dupIdx = 1;
            while (File.Exists(outPath))
            {
                dupIdx++;
                outPath = Path.Combine(outDir, $"{baseName}_{dupIdx}.dxf");
            }
            return outPath;
        }

        public static string ExportToDxf(Database sourceDb, ObjectId[] entityIds, Point3d baseWcs, string outDir, string baseName, out string errorMsg)
        {
            string outPath = ReserveOutputPath(outDir, baseName);
            return ExportToDxfPath(sourceDb, entityIds, baseWcs, outPath, out errorMsg);
        }

        public static string ExportToDxfPath(Database sourceDb, ObjectId[] entityIds, Point3d baseWcs, string outPath, out string errorMsg)
        {
            errorMsg = null;
            if (entityIds == null || entityIds.Length == 0)
            {
                errorMsg = "选中范围内没有可导出的有效实体";
                return null;
            }

            try
            {
                ObjectIdCollection objIds = new ObjectIdCollection(entityIds);
                using (Database destDb = new Database(true, true))
                {
                    destDb.Insunits = UnitsValue.Millimeters;
                    destDb.Insbase = Point3d.Origin;

                    IdMapping mapping = new IdMapping();
                    ObjectId destMsId = SymbolUtilityServices.GetBlockModelSpaceId(destDb);

                    sourceDb.WblockCloneObjects(objIds, destMsId, mapping, DuplicateRecordCloning.Replace, false);

                    Vector3d disp = Point3d.Origin - baseWcs;
                    if (disp.Length > 1e-6)
                    {
                        Matrix3d moveMatrix = Matrix3d.Displacement(disp);
                        using (Transaction tr = destDb.TransactionManager.StartTransaction())
                        {
                            foreach (IdPair pair in mapping)
                            {
                                if (pair.IsPrimary && pair.IsCloned && pair.Value.IsValid)
                                {
                                    if (tr.GetObject(pair.Value, OpenMode.ForWrite, false, true) is Entity clonedEnt)
                                    {
                                        clonedEnt.TransformBy(moveMatrix);
                                    }
                                }
                            }
                            tr.Commit();
                        }
                    }

                    destDb.DxfOut(outPath, 16, DwgVersion.AC1021);
                }
                return outPath;
            }
            catch (Exception ex)
            {
                errorMsg = ex.Message;
                return null;
            }
        }

        public static void InsertExternal1To1(Database destDb, string filePath, Point3d insertWcs)
        {
            using (Database extDb = new Database(false, true))
            {
                if (filePath.EndsWith(".dxf", StringComparison.OrdinalIgnoreCase))
                {
                    string logPath = Path.Combine(Path.GetTempPath(), "xzdc_dxf.log");
                    extDb.DxfIn(filePath, logPath);
                }
                else
                {
                    extDb.ReadDwgFile(filePath, FileOpenMode.OpenForReadAndAllShare, true, "");
                }

                string blkName = Path.GetFileNameWithoutExtension(filePath);
                using (Transaction tr = destDb.TransactionManager.StartTransaction())
                {
                    BlockTable bt = (BlockTable)tr.GetObject(destDb.BlockTableId, OpenMode.ForRead);
                    if (bt.Has(blkName))
                    {
                        blkName = $"{blkName}_{DateTime.Now:HHmmssfff}";
                    }
                    tr.Commit();
                }

                ObjectId blkDefId = destDb.Insert(blkName, extDb, true);

                using (Transaction tr = destDb.TransactionManager.StartTransaction())
                {
                    BlockTableRecord curSpace = (BlockTableRecord)tr.GetObject(destDb.CurrentSpaceId, OpenMode.ForWrite);
                    BlockTableRecord blkDef = (BlockTableRecord)tr.GetObject(blkDefId, OpenMode.ForRead);

                    using (BlockReference br = new BlockReference(insertWcs, blkDefId))
                    {
                        br.ScaleFactors = new Scale3d(1.0);
                        curSpace.AppendEntity(br);
                        tr.AddNewlyCreatedDBObject(br, true);

                        if (blkDef.HasAttributeDefinitions)
                        {
                            foreach (ObjectId objId in blkDef)
                            {
                                if (tr.GetObject(objId, OpenMode.ForRead) is AttributeDefinition attDef && !attDef.Constant)
                                {
                                    using (AttributeReference attRef = new AttributeReference())
                                    {
                                        attRef.SetAttributeFromBlock(attDef, br.BlockTransform);
                                        attRef.TextString = attDef.TextString;
                                        br.AttributeCollection.AppendAttribute(attRef);
                                        tr.AddNewlyCreatedDBObject(attRef, true);
                                    }
                                }
                            }
                        }
                    }
                    tr.Commit();
                }
            }
        }
    }
}
